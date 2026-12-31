#![allow(clippy::useless_conversion)]

use byteorder::{BigEndian, ByteOrder, LittleEndian};
use memmap2::MmapOptions;
use numpy::ndarray::Array2;
use numpy::{IntoPyArray, PyArray1};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::HashMap;
use std::fs::File;
use std::path::Path;
use std::sync::{Arc, Mutex};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Endianness {
    Little,
    Big,
}

#[derive(Debug, Clone)]
pub struct Block {
    pub tag: u32,
    pub offset: usize, // offset to the block data (after tag + size)
    pub size: usize,
    pub children: Vec<Block>,
}

#[derive(Debug, Clone)]
pub struct VarInfo {
    pub name: String,
    pub type_id: u32,
    pub format_id: u32,
    pub index: usize,
}

#[derive(Debug, Clone, Default)]
struct StepVarIndex {
    node_data: HashMap<u32, (usize, usize)>,
    domain_data: HashMap<u32, (usize, usize)>,
}

#[pyclass]
pub struct XpltFastParser {
    mmap: Arc<memmap2::Mmap>,
    endian: Endianness,
    pub num_nodes: usize,
    pub num_elements: usize,

    node_vars: Vec<VarInfo>,
    node_var_map: HashMap<String, usize>,
    domain_vars: Vec<VarInfo>,
    domain_var_map: HashMap<String, usize>,

    // Pre-indexed mesh geometry offsets (avoids re-parsing the whole file)
    coords_block: Option<(u32, usize, usize)>, // (tag, offset, size)
    domain_element_blocks: Vec<Vec<(usize, usize)>>, // per domain -> list of (offset, size)

    // Step index -> (data_offset, data_size) of State block (0x02000000)
    step_ranges: Vec<(usize, usize)>,
    // Lazily populated per-step variable offset index
    step_var_cache: Mutex<Vec<Option<StepVarIndex>>>,
}

#[pymethods]
impl XpltFastParser {
    #[new]
    pub fn new(filepath: &str) -> PyResult<Self> {
        let path = Path::new(filepath);
        if !path.exists() {
            return Err(pyo3::exceptions::PyFileNotFoundError::new_err(format!(
                "File not found: {}",
                filepath
            )));
        }

        let file = File::open(path)?;
        let mmap = unsafe { MmapOptions::new().map(&file)? };

        if mmap.len() < 4 {
            return Err(PyValueError::new_err("File too small"));
        }

        let magic = &mmap[0..4];
        let endian = if magic == b"BEF\0" {
            Endianness::Little
        } else if magic == b"\0FEB" {
            Endianness::Big
        } else {
            return Err(PyValueError::new_err("Invalid FEBio signature"));
        };

        // Top-level O(num_steps) scan: parse Root (0x01000000) deeply once,
        // and only record (offset, size) for each State block (0x02000000) without descending.
        let mut root_header_blocks = Vec::new();
        let mut step_ranges = Vec::new();
        let mut offset = 4usize;
        let file_len = mmap.len();

        while offset + 8 <= file_len {
            let tag = Self::read_u32(&mmap, offset, endian);
            let size = Self::read_u32(&mmap, offset + 4, endian) as usize;
            let data_start = offset + 8;
            if data_start.saturating_add(size) > file_len {
                break;
            }

            if tag == 0x02000000 {
                step_ranges.push((data_start, size));
            } else {
                let children = if Self::is_branch(tag) {
                    Self::parse_blocks(&mmap, data_start, data_start + size, endian, 1)
                } else {
                    Vec::new()
                };
                root_header_blocks.push(Block {
                    tag,
                    offset: data_start,
                    size,
                    children,
                });
            }

            offset = data_start + size;
        }

        // Metadata extraction: try 0x01010002 (Header) then 0x01041101 (Node Header -> size)
        let num_nodes = if let Some(n_block) = Self::find_block(&root_header_blocks, 0x01010002) {
            Self::read_u32(&mmap, n_block.offset, endian) as usize
        } else if let Some(n_block) = Self::find_block(&root_header_blocks, 0x01041101) {
            Self::read_u32(&mmap, n_block.offset, endian) as usize
        } else {
            0
        };

        // Pre-index base coordinates block once
        let coords_block = Self::find_block(&root_header_blocks, 0x01041001)
            .or_else(|| Self::find_block(&root_header_blocks, 0x01041200))
            .map(|b| (b.tag, b.offset, b.size));

        // Pre-index domains and element connectivity blocks once
        let mut num_elements = 0usize;
        let mut domains = Vec::new();
        Self::find_blocks(&root_header_blocks, 0x01042100, &mut domains);
        let mut domain_element_blocks = Vec::with_capacity(domains.len());

        for domain in &domains {
            if let Some(e_block) = Self::find_block(&domain.children, 0x01032104) {
                num_elements += Self::read_u32(&mmap, e_block.offset, endian) as usize;
            }
            let mut elem_blocks = Vec::new();
            Self::find_blocks(&domain.children, 0x01042201, &mut elem_blocks);
            domain_element_blocks.push(
                elem_blocks
                    .into_iter()
                    .map(|eb| (eb.offset, eb.size))
                    .collect(),
            );
        }

        let mut node_vars = Vec::new();
        let mut node_var_map = HashMap::new();
        let mut domain_vars = Vec::new();
        let mut domain_var_map = HashMap::new();

        // Dictionary extraction
        if let Some(dict_block) = Self::find_block(&root_header_blocks, 0x01020000) {
            for dict_section in &dict_block.children {
                let is_node = dict_section.tag == 0x01023000;
                let is_domain = dict_section.tag == 0x01024000;
                if is_node || is_domain {
                    let mut var_id_counter = 1usize;
                    for item in &dict_section.children {
                        if item.tag == 0x01020001 {
                            let mut name = String::new();
                            let mut type_id = 0;
                            let mut format_id = 0;
                            for prop in &item.children {
                                match prop.tag {
                                    0x01020002 => {
                                        type_id = Self::read_u32(&mmap, prop.offset, endian);
                                    }
                                    0x01020003 => {
                                        format_id = Self::read_u32(&mmap, prop.offset, endian);
                                    }
                                    0x01020004 => {
                                        let slice = &mmap[prop.offset..prop.offset + prop.size];
                                        let nul_pos =
                                            slice.iter().position(|&b| b == 0).unwrap_or(slice.len());
                                        name = String::from_utf8_lossy(&slice[..nul_pos])
                                            .into_owned();
                                    }
                                    _ => {}
                                }
                            }
                            if is_node {
                                let idx = node_vars.len();
                                node_var_map.insert(name.clone(), idx);
                                node_vars.push(VarInfo {
                                    name,
                                    type_id,
                                    format_id,
                                    index: var_id_counter,
                                });
                            } else {
                                let idx = domain_vars.len();
                                domain_var_map.insert(name.clone(), idx);
                                domain_vars.push(VarInfo {
                                    name,
                                    type_id,
                                    format_id,
                                    index: var_id_counter,
                                });
                            }
                            var_id_counter += 1;
                        }
                    }
                }
            }
        }

        let num_steps = step_ranges.len();
        Ok(XpltFastParser {
            mmap: Arc::new(mmap),
            endian,
            num_nodes,
            num_elements,
            node_vars,
            node_var_map,
            domain_vars,
            domain_var_map,
            coords_block,
            domain_element_blocks,
            step_ranges,
            step_var_cache: Mutex::new(vec![None; num_steps]),
        })
    }

    pub fn get_num_nodes(&self) -> usize {
        self.num_nodes
    }

    pub fn get_num_elements(&self) -> usize {
        self.num_elements
    }

    pub fn get_num_steps(&self) -> usize {
        self.step_ranges.len()
    }

    pub fn get_node_vars(&self) -> Vec<String> {
        self.node_vars.iter().map(|v| v.name.clone()).collect()
    }

    pub fn get_domain_vars(&self) -> Vec<String> {
        self.domain_vars.iter().map(|v| v.name.clone()).collect()
    }

    /// Return simulation timestamps for all steps without reading state variable payloads.
    pub fn get_step_times(&self) -> Vec<f32> {
        let mut times = Vec::with_capacity(self.step_ranges.len());
        for &(state_start, state_size) in &self.step_ranges {
            let state_end = state_start + state_size;
            let mut time_val = 0.0f32;
            let mut ptr = state_start;
            while ptr + 8 <= state_end {
                let tag = Self::read_u32(&self.mmap, ptr, self.endian);
                let sz = Self::read_u32(&self.mmap, ptr + 4, self.endian) as usize;
                let data_off = ptr + 8;
                if data_off + sz > state_end {
                    break;
                }
                if tag == 0x02010000 {
                    // State Header -> look for 0x02010001 (Time)
                    let mut hptr = data_off;
                    let hend = data_off + sz;
                    while hptr + 8 <= hend {
                        let htag = Self::read_u32(&self.mmap, hptr, self.endian);
                        let hsz = Self::read_u32(&self.mmap, hptr + 4, self.endian) as usize;
                        if htag == 0x02010001 && hptr + 8 + 4 <= hend {
                            time_val = Self::read_f32(&self.mmap, hptr + 8, self.endian);
                            break;
                        }
                        hptr += 8 + hsz;
                    }
                    break;
                }
                ptr = data_off + sz;
            }
            times.push(time_val);
        }
        times
    }

    /// Extract a node variable as a zero-overhead NumPy float32 array (1D or 2D).
    pub fn get_node_data<'py>(
        &self,
        py: Python<'py>,
        step_idx: usize,
        var_name: &str,
    ) -> PyResult<Bound<'py, pyo3::types::PyAny>> {
        if step_idx >= self.step_ranges.len() {
            return Err(PyValueError::new_err("Invalid step index"));
        }
        let &var_idx = self.node_var_map.get(var_name).ok_or_else(|| {
            PyValueError::new_err(format!("Node variable '{}' not found", var_name))
        })?;
        let var_info = &self.node_vars[var_idx];
        let var_id = var_info.index as u32;
        let comp_count = Self::component_count(var_info.type_id);

        let (data_offset, data_size) = self
            .lookup_step_var_block(step_idx, var_id, true)
            .ok_or_else(|| PyValueError::new_err("Data not found for variable in this step"))?;

        let values_flat =
            self.extract_region_floats(data_offset, data_size, self.num_nodes * comp_count);

        Self::flat_floats_to_pyarray(py, values_flat, comp_count)
    }

    /// Extract a node variable, compute magnitude if vector, and return (numpy 1D float32 array, min, max).
    pub fn get_node_scalars<'py>(
        &self,
        py: Python<'py>,
        step_idx: usize,
        var_name: &str,
    ) -> PyResult<(Bound<'py, PyArray1<f32>>, f32, f32)> {
        if step_idx >= self.step_ranges.len() {
            return Err(PyValueError::new_err("Invalid step index"));
        }
        let &var_idx = self.node_var_map.get(var_name).ok_or_else(|| {
            PyValueError::new_err(format!("Node variable '{}' not found", var_name))
        })?;
        let var_info = &self.node_vars[var_idx];
        let var_id = var_info.index as u32;
        let comp_count = Self::component_count(var_info.type_id);

        let (data_offset, data_size) = self
            .lookup_step_var_block(step_idx, var_id, true)
            .ok_or_else(|| PyValueError::new_err("Data not found for variable in this step"))?;

        let mut ptr = data_offset;
        let end = data_offset + data_size;
        let mut values_flat = Vec::with_capacity(self.num_nodes);
        let mut cmin = f32::INFINITY;
        let mut cmax = f32::NEG_INFINITY;

        while ptr + 8 <= end {
            let _region_id = Self::read_u32(&self.mmap, ptr, self.endian);
            let size = Self::read_u32(&self.mmap, ptr + 4, self.endian) as usize;
            ptr += 8;
            if ptr + size > end {
                break;
            }

            let region = &self.mmap[ptr..ptr + size];
            if comp_count == 3 {
                match self.endian {
                    Endianness::Little => {
                        for chunk in region.chunks_exact(12) {
                            let x = f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
                            let y = f32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]);
                            let z = f32::from_le_bytes([chunk[8], chunk[9], chunk[10], chunk[11]]);
                            let mag = (x * x + y * y + z * z).sqrt();
                            values_flat.push(mag);
                            if !mag.is_nan() {
                                if mag < cmin {
                                    cmin = mag;
                                }
                                if mag > cmax {
                                    cmax = mag;
                                }
                            }
                        }
                    }
                    Endianness::Big => {
                        for chunk in region.chunks_exact(12) {
                            let x = f32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
                            let y = f32::from_be_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]);
                            let z = f32::from_be_bytes([chunk[8], chunk[9], chunk[10], chunk[11]]);
                            let mag = (x * x + y * y + z * z).sqrt();
                            values_flat.push(mag);
                            if !mag.is_nan() {
                                if mag < cmin {
                                    cmin = mag;
                                }
                                if mag > cmax {
                                    cmax = mag;
                                }
                            }
                        }
                    }
                }
            } else {
                let stride = 4 * comp_count;
                match self.endian {
                    Endianness::Little => {
                        for chunk in region.chunks_exact(stride) {
                            let f = f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
                            values_flat.push(f);
                            if !f.is_nan() {
                                if f < cmin {
                                    cmin = f;
                                }
                                if f > cmax {
                                    cmax = f;
                                }
                            }
                        }
                    }
                    Endianness::Big => {
                        for chunk in region.chunks_exact(stride) {
                            let f = f32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
                            values_flat.push(f);
                            if !f.is_nan() {
                                if f < cmin {
                                    cmin = f;
                                }
                                if f > cmax {
                                    cmax = f;
                                }
                            }
                        }
                    }
                }
            }
            ptr += size;
        }

        if cmin.is_infinite() || cmax.is_infinite() {
            cmin = 0.0;
            cmax = 1.0;
        } else if cmax <= cmin {
            cmax = cmin + 1e-12;
        }

        let py_arr = PyArray1::from_vec_bound(py, values_flat);
        Ok((py_arr, cmin, cmax))
    }

    /// Extract a domain variable as a zero-overhead NumPy float32 array (1D or 2D).
    pub fn get_domain_data<'py>(
        &self,
        py: Python<'py>,
        step_idx: usize,
        var_name: &str,
    ) -> PyResult<Bound<'py, pyo3::types::PyAny>> {
        if step_idx >= self.step_ranges.len() {
            return Err(PyValueError::new_err("Invalid step index"));
        }
        let &var_idx = self.domain_var_map.get(var_name).ok_or_else(|| {
            PyValueError::new_err(format!("Domain variable '{}' not found", var_name))
        })?;
        let var_info = &self.domain_vars[var_idx];
        let var_id = var_info.index as u32;
        let comp_count = Self::component_count(var_info.type_id);

        let (data_offset, data_size) = self
            .lookup_step_var_block(step_idx, var_id, false)
            .ok_or_else(|| PyValueError::new_err("Data not found for variable in this step"))?;

        let values_flat =
            self.extract_region_floats(data_offset, data_size, self.num_elements * comp_count);

        Self::flat_floats_to_pyarray(py, values_flat, comp_count)
    }

    /// Extract base node coordinates as a contiguous NumPy float32 array of shape (N, 3).
    pub fn get_base_coordinates<'py>(
        &self,
        py: Python<'py>,
    ) -> PyResult<Bound<'py, pyo3::types::PyAny>> {
        let (tag, offset, size) = self.coords_block.ok_or_else(|| {
            PyValueError::new_err("Node coordinates block (0x01041001/0x01041200) not found")
        })?;

        let slice = &self.mmap[offset..offset + size];

        if tag == 0x01041200 {
            // XPLT 2.0: [node_id: u32, x: f32, y: f32, z: f32] (16 bytes per node)
            let num_items = size / 16;
            let mut flat = Vec::with_capacity(num_items * 3);
            match self.endian {
                Endianness::Little => {
                    for chunk in slice.chunks_exact(16) {
                        flat.push(f32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]));
                        flat.push(f32::from_le_bytes([chunk[8], chunk[9], chunk[10], chunk[11]]));
                        flat.push(f32::from_le_bytes([chunk[12], chunk[13], chunk[14], chunk[15]]));
                    }
                }
                Endianness::Big => {
                    for chunk in slice.chunks_exact(16) {
                        flat.push(f32::from_be_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]));
                        flat.push(f32::from_be_bytes([chunk[8], chunk[9], chunk[10], chunk[11]]));
                        flat.push(f32::from_be_bytes([chunk[12], chunk[13], chunk[14], chunk[15]]));
                    }
                }
            }
            Self::flat_floats_to_pyarray(py, flat, 3)
        } else {
            // XPLT 1.0: packed [x, y, z] f32s (12 bytes per node) -> single memcpy on LE!
            let num_items = size / 12;
            let mut flat = Vec::with_capacity(num_items * 3);
            Self::append_f32_bulk(&slice[..num_items * 12], self.endian, &mut flat);
            Self::flat_floats_to_pyarray(py, flat, 3)
        }
    }

    /// Extract element connectivity array from domain as a 1D NumPy uint32 array.
    pub fn get_domain_elements<'py>(
        &self,
        py: Python<'py>,
        domain_idx: usize,
    ) -> PyResult<Bound<'py, pyo3::types::PyAny>> {
        if domain_idx >= self.domain_element_blocks.len() {
            return Err(PyValueError::new_err(format!(
                "Invalid domain index. Found {} domains.",
                self.domain_element_blocks.len()
            )));
        }

        let elem_blocks = &self.domain_element_blocks[domain_idx];
        let total_ints: usize = elem_blocks.iter().map(|&(_, sz)| sz / 4).sum();
        if total_ints == 0 {
            return Err(PyValueError::new_err(
                "Elements (0x01042201) not found in domain",
            ));
        }

        let mut all_ints = Vec::with_capacity(total_ints);
        for &(offset, size) in elem_blocks {
            Self::append_u32_bulk(&self.mmap[offset..offset + size], self.endian, &mut all_ints);
        }

        Ok(PyArray1::from_vec_bound(py, all_ints).into_any())
    }
}

impl XpltFastParser {
    #[inline]
    fn component_count(item_type: u32) -> usize {
        match item_type {
            0 => 1, // FLOAT
            1 => 3, // VEC3F
            2 => 6, // MAT3FS
            _ => 1,
        }
    }

    fn flat_floats_to_pyarray<'py>(
        py: Python<'py>,
        values_flat: Vec<f32>,
        comp_count: usize,
    ) -> PyResult<Bound<'py, pyo3::types::PyAny>> {
        if comp_count == 1 {
            return Ok(PyArray1::from_vec_bound(py, values_flat).into_any());
        }
        let num_items = values_flat.len() / comp_count;
        let usable = num_items * comp_count;
        let mut flat = values_flat;
        flat.truncate(usable);
        let arr = Array2::from_shape_vec((num_items, comp_count), flat)
            .map_err(|e| PyValueError::new_err(format!("Array shape error: {}", e)))?;
        Ok(arr.into_pyarray_bound(py).into_any())
    }

    #[inline]
    fn append_f32_bulk(slice: &[u8], endian: Endianness, dst: &mut Vec<f32>) {
        let n = slice.len() / 4;
        if n == 0 {
            return;
        }
        #[cfg(target_endian = "little")]
        if endian == Endianness::Little {
            let start = dst.len();
            dst.resize(start + n, 0.0f32);
            let dst_bytes: &mut [u8] = bytemuck::cast_slice_mut(&mut dst[start..start + n]);
            dst_bytes.copy_from_slice(&slice[..n * 4]);
            return;
        }
        dst.reserve(n);
        match endian {
            Endianness::Little => {
                for chunk in slice.chunks_exact(4) {
                    dst.push(f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
                }
            }
            Endianness::Big => {
                for chunk in slice.chunks_exact(4) {
                    dst.push(f32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
                }
            }
        }
    }

    #[inline]
    fn append_u32_bulk(slice: &[u8], endian: Endianness, dst: &mut Vec<u32>) {
        let n = slice.len() / 4;
        if n == 0 {
            return;
        }
        #[cfg(target_endian = "little")]
        if endian == Endianness::Little {
            let start = dst.len();
            dst.resize(start + n, 0u32);
            let dst_bytes: &mut [u8] = bytemuck::cast_slice_mut(&mut dst[start..start + n]);
            dst_bytes.copy_from_slice(&slice[..n * 4]);
            return;
        }
        dst.reserve(n);
        match endian {
            Endianness::Little => {
                for chunk in slice.chunks_exact(4) {
                    dst.push(u32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
                }
            }
            Endianness::Big => {
                for chunk in slice.chunks_exact(4) {
                    dst.push(u32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
                }
            }
        }
    }

    fn extract_region_floats(
        &self,
        data_offset: usize,
        data_size: usize,
        capacity_hint: usize,
    ) -> Vec<f32> {
        let mut ptr = data_offset;
        let end = data_offset + data_size;
        let mut values_flat = Vec::with_capacity(capacity_hint);

        while ptr + 8 <= end {
            let _region_id = Self::read_u32(&self.mmap, ptr, self.endian);
            let size = Self::read_u32(&self.mmap, ptr + 4, self.endian) as usize;
            ptr += 8;
            if ptr + size > end {
                break;
            }
            Self::append_f32_bulk(&self.mmap[ptr..ptr + size], self.endian, &mut values_flat);
            ptr += size;
        }

        values_flat
    }

    /// Lazily index a single State block's variable offsets (bounded strictly to that step's byte range).
    fn lookup_step_var_block(
        &self,
        step_idx: usize,
        var_id: u32,
        is_node: bool,
    ) -> Option<(usize, usize)> {
        {
            let guard = self.step_var_cache.lock().ok()?;
            if let Some(ref index) = guard[step_idx] {
                return if is_node {
                    index.node_data.get(&var_id).copied()
                } else {
                    index.domain_data.get(&var_id).copied()
                };
            }
        }

        // Parse ONLY this single step's byte range (fixes O(N^2) EOF scan bug)
        let (state_start, state_size) = self.step_ranges[step_idx];
        let parsed = self.parse_single_state_vars(state_start, state_start + state_size);
        let result = if is_node {
            parsed.node_data.get(&var_id).copied()
        } else {
            parsed.domain_data.get(&var_id).copied()
        };

        if let Ok(mut guard) = self.step_var_cache.lock() {
            if guard[step_idx].is_none() {
                guard[step_idx] = Some(parsed);
            }
        }

        result
    }

    fn parse_single_state_vars(&self, state_start: usize, state_end: usize) -> StepVarIndex {
        let mut index = StepVarIndex::default();
        let mut ptr = state_start;

        while ptr + 8 <= state_end {
            let tag = Self::read_u32(&self.mmap, ptr, self.endian);
            let sz = Self::read_u32(&self.mmap, ptr + 4, self.endian) as usize;
            let data_off = ptr + 8;
            if data_off.saturating_add(sz) > state_end {
                break;
            }
            if tag == 0x02020000 {
                // State Data
                let sd_end = data_off + sz;
                let mut sd_ptr = data_off;
                while sd_ptr + 8 <= sd_end {
                    let sd_tag = Self::read_u32(&self.mmap, sd_ptr, self.endian);
                    let sd_sz = Self::read_u32(&self.mmap, sd_ptr + 4, self.endian) as usize;
                    let sd_data = sd_ptr + 8;
                    if sd_data.saturating_add(sd_sz) > sd_end {
                        break;
                    }
                    if sd_tag == 0x02020300 || sd_tag == 0x02020400 {
                        let target_map = if sd_tag == 0x02020300 {
                            &mut index.node_data
                        } else {
                            &mut index.domain_data
                        };
                        let sv_end = sd_data + sd_sz;
                        let mut sv_ptr = sd_data;
                        while sv_ptr + 8 <= sv_end {
                            let sv_tag = Self::read_u32(&self.mmap, sv_ptr, self.endian);
                            let sv_sz =
                                Self::read_u32(&self.mmap, sv_ptr + 4, self.endian) as usize;
                            let sv_data = sv_ptr + 8;
                            if sv_data.saturating_add(sv_sz) > sv_end {
                                break;
                            }
                            if sv_tag == 0x02020001 {
                                let p_end = sv_data + sv_sz;
                                let mut p_ptr = sv_data;
                                let mut this_var_id = 0u32;
                                let mut this_data = None;
                                while p_ptr + 8 <= p_end {
                                    let p_tag = Self::read_u32(&self.mmap, p_ptr, self.endian);
                                    let p_sz = Self::read_u32(&self.mmap, p_ptr + 4, self.endian)
                                        as usize;
                                    let p_data = p_ptr + 8;
                                    if p_data.saturating_add(p_sz) > p_end {
                                        break;
                                    }
                                    if p_tag == 0x02020002 {
                                        this_var_id =
                                            Self::read_u32(&self.mmap, p_data, self.endian);
                                    } else if p_tag == 0x02020003 {
                                        this_data = Some((p_data, p_sz));
                                    }
                                    p_ptr = p_data + p_sz;
                                }
                                if this_var_id != 0 {
                                    if let Some(span) = this_data {
                                        target_map.insert(this_var_id, span);
                                    }
                                }
                            }
                            sv_ptr = sv_data + sv_sz;
                        }
                    }
                    sd_ptr = sd_data + sd_sz;
                }
            }
            ptr = data_off + sz;
        }

        index
    }

    fn find_block(blocks: &[Block], target_tag: u32) -> Option<&Block> {
        for b in blocks {
            if b.tag == target_tag {
                return Some(b);
            }
            if let Some(res) = Self::find_block(&b.children, target_tag) {
                return Some(res);
            }
        }
        None
    }

    fn find_blocks<'a>(blocks: &'a [Block], target_tag: u32, results: &mut Vec<&'a Block>) {
        for b in blocks {
            if b.tag == target_tag {
                results.push(b);
            }
            Self::find_blocks(&b.children, target_tag, results);
        }
    }

    #[inline]
    fn read_u32(data: &[u8], offset: usize, endian: Endianness) -> u32 {
        if offset + 4 > data.len() {
            return 0;
        }
        match endian {
            Endianness::Little => LittleEndian::read_u32(&data[offset..offset + 4]),
            Endianness::Big => BigEndian::read_u32(&data[offset..offset + 4]),
        }
    }

    #[inline]
    fn read_f32(data: &[u8], offset: usize, endian: Endianness) -> f32 {
        if offset + 4 > data.len() {
            return 0.0;
        }
        match endian {
            Endianness::Little => LittleEndian::read_f32(&data[offset..offset + 4]),
            Endianness::Big => BigEndian::read_f32(&data[offset..offset + 4]),
        }
    }

    #[inline]
    fn is_branch(tag: u32) -> bool {
        matches!(
            tag,
            0x01000000
                | 0x01010000
                | 0x01020000
                | 0x01021000
                | 0x01022000
                | 0x01023000
                | 0x01024000
                | 0x01025000
                | 0x01020001
                | 0x01030000
                | 0x01030001
                | 0x01040000
                | 0x01041000
                | 0x01041100
                | 0x01042000
                | 0x01042100
                | 0x01042101
                | 0x01042200
                | 0x01043000
                | 0x01043100
                | 0x01043101
                | 0x01043200
                | 0x01044000
                | 0x01044100
                | 0x01045000
                | 0x01045100
                | 0x01050000
                | 0x02000000
                | 0x02010000
                | 0x02020000
                | 0x02020300
                | 0x02020400
                | 0x02020001
        )
    }

    fn parse_blocks(
        data: &[u8],
        mut offset: usize,
        end_limit: usize,
        endian: Endianness,
        depth: usize,
    ) -> Vec<Block> {
        let mut blocks = Vec::new();
        while offset + 8 <= end_limit && offset + 8 <= data.len() {
            let tag = Self::read_u32(data, offset, endian);
            let size = Self::read_u32(data, offset + 4, endian) as usize;

            if offset + 8 + size > data.len() || offset + 8 + size > end_limit {
                break;
            }

            let children = if Self::is_branch(tag) && depth < 10 {
                Self::parse_blocks(data, offset + 8, offset + 8 + size, endian, depth + 1)
            } else {
                Vec::new()
            };

            blocks.push(Block {
                tag,
                offset: offset + 8,
                size,
                children,
            });

            offset += 8 + size;
        }
        blocks
    }
}
