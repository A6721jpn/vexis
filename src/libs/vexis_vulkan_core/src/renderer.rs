#![allow(clippy::useless_conversion)]

use numpy::PyReadonlyArray1;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use vulkano::buffer::{Buffer, BufferCreateInfo, BufferUsage, Subbuffer};
use vulkano::command_buffer::allocator::StandardCommandBufferAllocator;
use vulkano::command_buffer::{
    AutoCommandBufferBuilder, CommandBufferUsage, CopyBufferInfo, CopyImageToBufferInfo,
    RenderPassBeginInfo, SubpassBeginInfo, SubpassContents,
};
use vulkano::device::physical::PhysicalDeviceType;
use vulkano::device::{Device, DeviceCreateInfo, DeviceExtensions, Queue, QueueCreateInfo};
use vulkano::format::Format;
use vulkano::image::{view::ImageView, Image, ImageCreateInfo, ImageType, ImageUsage};
use vulkano::instance::{Instance, InstanceCreateInfo, InstanceExtensions};
use vulkano::memory::allocator::{AllocationCreateInfo, MemoryTypeFilter, StandardMemoryAllocator};
use vulkano::pipeline::graphics::color_blend::{ColorBlendAttachmentState, ColorBlendState};
use vulkano::pipeline::graphics::depth_stencil::{DepthState, DepthStencilState};
use vulkano::pipeline::graphics::input_assembly::InputAssemblyState;
use vulkano::pipeline::graphics::multisample::MultisampleState;
use vulkano::pipeline::graphics::rasterization::RasterizationState;
use vulkano::pipeline::graphics::vertex_input::{
    Vertex as VulkanoVertex, VertexInputAttributeDescription, VertexInputBindingDescription,
    VertexInputRate, VertexInputState,
};
use vulkano::pipeline::graphics::viewport::{Scissor, Viewport, ViewportState};
use vulkano::pipeline::graphics::GraphicsPipelineCreateInfo;
use vulkano::pipeline::layout::{PipelineLayout, PipelineLayoutCreateInfo, PushConstantRange};
use vulkano::pipeline::{DynamicState, GraphicsPipeline, Pipeline, PipelineShaderStageCreateInfo};
use vulkano::render_pass::{Framebuffer, FramebufferCreateInfo, RenderPass, Subpass};
use vulkano::shader::{ShaderModule, ShaderStages};
use vulkano::sync::{self, GpuFuture};
use vulkano::{DeviceSize, VulkanLibrary};

use bytemuck::{Pod, Zeroable};
use std::sync::Arc;

#[repr(C)]
#[derive(Clone, Copy, Debug, Default, Pod, Zeroable)]
pub struct PushConstants {
    pub mvp: [[f32; 4]; 4],
    pub min_val: f32,
    pub max_val: f32,
}

#[derive(VulkanoVertex, Clone, Copy, Debug, Default, Pod, Zeroable)]
#[repr(C)]
pub struct PositionVertex {
    #[format(R32G32B32_SFLOAT)]
    pub position: [f32; 3],
}

#[derive(VulkanoVertex, Clone, Copy, Debug, Default, Pod, Zeroable)]
#[repr(C)]
pub struct ScalarVertex {
    #[format(R32_SFLOAT)]
    pub scalar: f32,
}

fn compile_shader(
    src: &str,
    stage: naga::ShaderStage,
    _entry_point: &str,
) -> Result<Vec<u32>, String> {
    let mut frontend = naga::front::glsl::Frontend::default();
    let options = naga::front::glsl::Options {
        stage,
        defines: naga::FastHashMap::default(),
    };
    let module = frontend
        .parse(&options, src)
        .map_err(|e| format!("GLSL parse error: {:?}", e))?;
    let mut validator = naga::valid::Validator::new(
        naga::valid::ValidationFlags::all(),
        naga::valid::Capabilities::all(),
    );
    let info = validator
        .validate(&module)
        .map_err(|e| format!("Validation error: {:?}", e))?;
    // Release SPIR-V without DEBUG overhead
    let spv_options = naga::back::spv::Options {
        flags: naga::back::spv::WriterFlags::empty(),
        ..Default::default()
    };
    let mut writer = naga::back::spv::Writer::new(&spv_options)
        .map_err(|e| format!("SPV writer error: {:?}", e))?;
    let mut spv = Vec::new();
    writer
        .write(&module, &info, None, &None, &mut spv)
        .map_err(|e| format!("SPV write error: {:?}", e))?;
    Ok(spv)
}

#[pyclass]
pub struct VulkanRenderer {
    width: u32,
    height: u32,
    _instance: Arc<Instance>,
    device: Arc<Device>,
    queue: Arc<Queue>,
    allocator: Arc<StandardMemoryAllocator>,
    command_buffer_allocator: StandardCommandBufferAllocator,
    render_pass: Arc<RenderPass>,
    pipeline: Arc<GraphicsPipeline>,

    // Persistent GPU/host resources reused across frames (zero per-frame allocations)
    color_image: Option<Arc<Image>>,
    depth_image: Option<Arc<Image>>,
    framebuffer: Option<Arc<Framebuffer>>,
    readback_buffer: Option<Subbuffer<[u8]>>,
    positions_buffer: Option<Subbuffer<[PositionVertex]>>,
    indices_buffer: Option<Subbuffer<[u32]>>,
    scalar_buffer: Option<Subbuffer<[ScalarVertex]>>,
    scalar_capacity: usize,
    has_scalars: bool,
    num_indices: u32,
}

impl VulkanRenderer {
    fn upload_scalars_slice(&mut self, values: &[f32]) -> PyResult<()> {
        if values.is_empty() {
            self.has_scalars = false;
            return Ok(());
        }

        let verts: &[ScalarVertex] = bytemuck::cast_slice(values);
        let needed = verts.len();

        if self.scalar_capacity >= needed {
            if let Some(ref buf) = self.scalar_buffer {
                let mut mapped = buf.write().map_err(|e| {
                    PyErr::new::<PyRuntimeError, _>(format!("Failed to map scalar buffer: {}", e))
                })?;
                mapped[..needed].copy_from_slice(verts);
                self.has_scalars = true;
                return Ok(());
            }
        }

        // Allocate reusable host-visible scalar buffer once (or grow on larger mesh)
        let buf = Buffer::new_slice::<ScalarVertex>(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::VERTEX_BUFFER,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_HOST
                    | MemoryTypeFilter::HOST_SEQUENTIAL_WRITE,
                ..Default::default()
            },
            needed as DeviceSize,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to allocate scalar buffer: {}", e))
        })?;

        {
            let mut mapped = buf.write().map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to write scalar buffer: {}", e))
            })?;
            mapped.copy_from_slice(verts);
        }

        self.scalar_buffer = Some(buf);
        self.scalar_capacity = needed;
        self.has_scalars = true;
        Ok(())
    }

    fn execute_render<'py>(
        &self,
        py: Python<'py>,
        mvp_matrix: [[f32; 4]; 4],
        min_val: f32,
        max_val: f32,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let byte_len = (self.width as usize) * (self.height as usize) * 4;
        if self.framebuffer.is_none()
            || self.positions_buffer.is_none()
            || self.indices_buffer.is_none()
            || self.color_image.is_none()
            || self.readback_buffer.is_none()
            || !self.has_scalars
            || self.scalar_buffer.is_none()
            || byte_len == 0
        {
            let zeros = vec![0u8; byte_len];
            return Ok(PyBytes::new_bound(py, &zeros));
        }

        let pos_buf = self.positions_buffer.as_ref().unwrap().clone();
        let idx_buf = self.indices_buffer.as_ref().unwrap().clone();
        let scalar_buf = self.scalar_buffer.as_ref().unwrap().clone();
        let fb = self.framebuffer.as_ref().unwrap().clone();
        let img = self.color_image.as_ref().unwrap().clone();
        let readback = self.readback_buffer.as_ref().unwrap().clone();

        let viewport = Viewport {
            offset: [0.0, 0.0],
            extent: [self.width as f32, self.height as f32],
            depth_range: 0.0..=1.0,
        };
        let scissor = Scissor {
            offset: [0, 0],
            extent: [self.width, self.height],
        };

        let push_constants = PushConstants {
            mvp: mvp_matrix,
            min_val,
            max_val,
        };

        let mut builder = AutoCommandBufferBuilder::primary(
            &self.command_buffer_allocator,
            self.queue.queue_family_index(),
            CommandBufferUsage::OneTimeSubmit,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!(
                "Failed to create command buffer builder: {}",
                e
            ))
        })?;

        builder
            .begin_render_pass(
                RenderPassBeginInfo {
                    clear_values: vec![Some([0.059, 0.059, 0.102, 1.0].into()), Some(1f32.into())],
                    ..RenderPassBeginInfo::framebuffer(fb)
                },
                SubpassBeginInfo {
                    contents: SubpassContents::Inline,
                    ..Default::default()
                },
            )
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to begin render pass: {}", e))
            })?
            .set_viewport(0, [viewport].into_iter().collect())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to set viewport: {}", e))
            })?
            .set_scissor(0, [scissor].into_iter().collect())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to set scissor: {}", e))
            })?
            .bind_pipeline_graphics(self.pipeline.clone())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind pipeline: {}", e))
            })?
            .push_constants(self.pipeline.layout().clone(), 0, push_constants)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to push constants: {}", e))
            })?
            .bind_vertex_buffers(0, pos_buf)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind positions: {}", e))
            })?
            .bind_vertex_buffers(1, scalar_buf)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind scalars: {}", e))
            })?
            .bind_index_buffer(idx_buf)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind indices: {}", e))
            })?
            .draw_indexed(self.num_indices, 1, 0, 0, 0)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to draw indexed: {}", e))
            })?;

        builder
            .end_render_pass(Default::default())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to end render pass: {}", e))
            })?
            .copy_image_to_buffer(CopyImageToBufferInfo::image_buffer(img, readback.clone()))
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to copy image to buffer: {}", e))
            })?;

        let command_buffer = builder.build().map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to build command buffer: {}", e))
        })?;

        let future = sync::now(self.device.clone())
            .then_execute(self.queue.clone(), command_buffer)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to execute command buffer: {}", e))
            })?
            .then_signal_fence_and_flush()
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to flush future: {}", e))
            })?;

        // Release Python GIL while waiting for GPU fence completion
        py.allow_threads(|| future.wait(None)).map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to wait on future: {}", e))
        })?;

        let buffer_content = readback.read().map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to read buffer: {}", e))
        })?;

        // Single memcpy directly into Python bytes object (eliminates 8.3M PyLong allocations at 1080p)
        Ok(PyBytes::new_bound(py, &buffer_content))
    }
}

#[pymethods]
impl VulkanRenderer {
    #[new]
    pub fn new(width: u32, height: u32) -> PyResult<Self> {
        let library = VulkanLibrary::new().map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to load Vulkan library: {}", e))
        })?;

        let instance = Instance::new(
            library,
            InstanceCreateInfo {
                enabled_extensions: InstanceExtensions::empty(),
                ..Default::default()
            },
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create Vulkan instance: {}", e))
        })?;

        let device_extensions = DeviceExtensions {
            khr_storage_buffer_storage_class: true,
            ..DeviceExtensions::empty()
        };

        // Prefer discrete GPU over integrated/virtual/CPU devices
        let (physical_device, queue_family_index) = instance
            .enumerate_physical_devices()
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!(
                    "Failed to enumerate physical devices: {}",
                    e
                ))
            })?
            .filter(|p| p.supported_extensions().contains(&device_extensions))
            .filter_map(|p| {
                p.queue_family_properties()
                    .iter()
                    .enumerate()
                    .position(|(_, q)| {
                        q.queue_flags
                            .intersects(vulkano::device::QueueFlags::GRAPHICS)
                    })
                    .map(|q| (p, q as u32))
            })
            .min_by_key(|(p, _)| match p.properties().device_type {
                PhysicalDeviceType::DiscreteGpu => 0,
                PhysicalDeviceType::IntegratedGpu => 1,
                PhysicalDeviceType::VirtualGpu => 2,
                PhysicalDeviceType::Cpu => 3,
                PhysicalDeviceType::Other => 4,
                _ => 5,
            })
            .ok_or_else(|| {
                PyErr::new::<PyRuntimeError, _>("No suitable Vulkan graphics device found")
            })?;

        let (device, mut queues) = Device::new(
            physical_device,
            DeviceCreateInfo {
                queue_create_infos: vec![QueueCreateInfo {
                    queue_family_index,
                    ..Default::default()
                }],
                enabled_extensions: device_extensions,
                ..Default::default()
            },
        )
        .map_err(|e| PyErr::new::<PyRuntimeError, _>(format!("Failed to create device: {}", e)))?;

        let queue = queues
            .next()
            .ok_or_else(|| PyErr::new::<PyRuntimeError, _>("Failed to get queue"))?;
        let allocator = Arc::new(StandardMemoryAllocator::new_default(device.clone()));
        let command_buffer_allocator =
            StandardCommandBufferAllocator::new(device.clone(), Default::default());

        let render_pass = vulkano::single_pass_renderpass!(
            device.clone(),
            attachments: {
                color: {
                    format: Format::R8G8B8A8_UNORM,
                    samples: 1,
                    load_op: Clear,
                    store_op: Store,
                },
                depth: {
                    format: Format::D16_UNORM,
                    samples: 1,
                    load_op: Clear,
                    store_op: DontCare,
                }
            },
            pass: {
                color: [color],
                depth_stencil: {depth}
            }
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create render pass: {}", e))
        })?;

        let vs_src = r"
            #version 450
            layout(push_constant) uniform PushConstants {
                mat4 mvp;
                float min_val;
                float max_val;
            } pc;
            layout(location = 0) in vec3 position;
            layout(location = 1) in float scalar;
            layout(location = 0) out float v_scalar;
            void main() {
                gl_Position = pc.mvp * vec4(position, 1.0);
                v_scalar = scalar;
            }
        ";
        let fs_src = r"
            #version 450
            layout(push_constant) uniform PushConstants {
                mat4 mvp;
                float min_val;
                float max_val;
            } pc;
            layout(location = 0) in float v_scalar;
            layout(location = 0) out vec4 f_color;
            void main() {
                float denom = max(pc.max_val - pc.min_val, 1e-12);
                float t = clamp((v_scalar - pc.min_val) / denom, 0.0, 1.0);
                float r = clamp(1.5 - abs(4.0 * t - 3.0), 0.0, 1.0);
                float g = clamp(1.5 - abs(4.0 * t - 2.0), 0.0, 1.0);
                float b = clamp(1.5 - abs(4.0 * t - 1.0), 0.0, 1.0);
                f_color = vec4(r, g, b, 1.0);
            }
        ";

        let vs_spv = compile_shader(vs_src, naga::ShaderStage::Vertex, "main")
            .map_err(PyRuntimeError::new_err)?;
        let fs_spv = compile_shader(fs_src, naga::ShaderStage::Fragment, "main")
            .map_err(PyRuntimeError::new_err)?;

        let vs_module = unsafe {
            ShaderModule::new(
                device.clone(),
                vulkano::shader::ShaderModuleCreateInfo::new(&vs_spv),
            )
        }
        .map_err(|e| PyErr::new::<PyRuntimeError, _>(format!("VS creation error: {:?}", e)))?;
        let fs_module = unsafe {
            ShaderModule::new(
                device.clone(),
                vulkano::shader::ShaderModuleCreateInfo::new(&fs_spv),
            )
        }
        .map_err(|e| PyErr::new::<PyRuntimeError, _>(format!("FS creation error: {:?}", e)))?;

        let vs_entry = vs_module
            .entry_point("main")
            .ok_or_else(|| PyErr::new::<PyRuntimeError, _>("Failed to find VS entry point"))?;
        let fs_entry = fs_module
            .entry_point("main")
            .ok_or_else(|| PyErr::new::<PyRuntimeError, _>("Failed to find FS entry point"))?;

        let pipeline_layout = PipelineLayout::new(
            device.clone(),
            PipelineLayoutCreateInfo {
                push_constant_ranges: vec![PushConstantRange {
                    stages: ShaderStages::VERTEX | ShaderStages::FRAGMENT,
                    offset: 0,
                    size: std::mem::size_of::<PushConstants>() as u32,
                }],
                ..Default::default()
            },
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create pipeline layout: {}", e))
        })?;

        let subpass = Subpass::from(render_pass.clone(), 0)
            .ok_or_else(|| PyErr::new::<PyRuntimeError, _>("Failed to get subpass"))?;

        // Dynamic Viewport + Scissor so resize() never requires rebuilding the pipeline
        let pipeline = GraphicsPipeline::new(
            device.clone(),
            None,
            GraphicsPipelineCreateInfo {
                stages: vec![
                    PipelineShaderStageCreateInfo::new(vs_entry),
                    PipelineShaderStageCreateInfo::new(fs_entry),
                ]
                .into(),
                vertex_input_state: Some(
                    VertexInputState::new()
                        .binding(
                            0,
                            VertexInputBindingDescription {
                                stride: std::mem::size_of::<PositionVertex>() as u32,
                                input_rate: VertexInputRate::Vertex,
                            },
                        )
                        .binding(
                            1,
                            VertexInputBindingDescription {
                                stride: std::mem::size_of::<ScalarVertex>() as u32,
                                input_rate: VertexInputRate::Vertex,
                            },
                        )
                        .attribute(
                            0,
                            VertexInputAttributeDescription {
                                binding: 0,
                                format: Format::R32G32B32_SFLOAT,
                                offset: 0,
                            },
                        )
                        .attribute(
                            1,
                            VertexInputAttributeDescription {
                                binding: 1,
                                format: Format::R32_SFLOAT,
                                offset: 0,
                            },
                        ),
                ),
                input_assembly_state: Some(InputAssemblyState::default()),
                viewport_state: Some(ViewportState::default()),
                dynamic_state: [DynamicState::Viewport, DynamicState::Scissor]
                    .into_iter()
                    .collect(),
                rasterization_state: Some(RasterizationState::default()),
                multisample_state: Some(MultisampleState::default()),
                depth_stencil_state: Some(DepthStencilState {
                    depth: Some(DepthState::simple()),
                    ..Default::default()
                }),
                color_blend_state: Some(ColorBlendState::with_attachment_states(
                    1,
                    ColorBlendAttachmentState::default(),
                )),
                subpass: Some(subpass.into()),
                ..GraphicsPipelineCreateInfo::layout(pipeline_layout)
            },
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create pipeline: {}", e))
        })?;

        let mut renderer = VulkanRenderer {
            width: 0,
            height: 0,
            _instance: instance,
            device,
            queue,
            allocator,
            command_buffer_allocator,
            render_pass,
            pipeline,
            color_image: None,
            depth_image: None,
            framebuffer: None,
            readback_buffer: None,
            positions_buffer: None,
            indices_buffer: None,
            scalar_buffer: None,
            scalar_capacity: 0,
            has_scalars: false,
            num_indices: 0,
        };

        let _ = renderer.resize(width, height);

        Ok(renderer)
    }

    pub fn resize(&mut self, width: u32, height: u32) -> PyResult<()> {
        if width == self.width && height == self.height && self.framebuffer.is_some() {
            return Ok(());
        }
        self.width = width;
        self.height = height;

        if width == 0 || height == 0 {
            self.color_image = None;
            self.depth_image = None;
            self.framebuffer = None;
            self.readback_buffer = None;
            return Ok(());
        }

        let image = Image::new(
            self.allocator.clone(),
            ImageCreateInfo {
                image_type: ImageType::Dim2d,
                format: Format::R8G8B8A8_UNORM,
                extent: [self.width, self.height, 1],
                usage: ImageUsage::COLOR_ATTACHMENT | ImageUsage::TRANSFER_SRC,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_DEVICE,
                ..Default::default()
            },
        )
        .map_err(|e| PyErr::new::<PyRuntimeError, _>(format!("Failed to create image: {}", e)))?;

        let view = ImageView::new_default(image.clone()).map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create image view: {}", e))
        })?;

        let depth_buffer = Image::new(
            self.allocator.clone(),
            ImageCreateInfo {
                image_type: ImageType::Dim2d,
                format: Format::D16_UNORM,
                extent: [self.width, self.height, 1],
                usage: ImageUsage::DEPTH_STENCIL_ATTACHMENT,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_DEVICE,
                ..Default::default()
            },
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create depth buffer: {}", e))
        })?;

        let depth_view = ImageView::new_default(depth_buffer.clone()).map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create depth buffer view: {}", e))
        })?;

        let framebuffer = Framebuffer::new(
            self.render_pass.clone(),
            FramebufferCreateInfo {
                attachments: vec![view, depth_view],
                ..Default::default()
            },
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create framebuffer: {}", e))
        })?;

        // Allocate reusable host-visible readback buffer ONCE per resize (eliminates 8.3MB per-frame alloc/zeroing)
        let readback_buffer = Buffer::new_slice::<u8>(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::TRANSFER_DST,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_HOST
                    | MemoryTypeFilter::HOST_RANDOM_ACCESS,
                ..Default::default()
            },
            (self.width as DeviceSize) * (self.height as DeviceSize) * 4,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create readback buffer: {}", e))
        })?;

        self.color_image = Some(image);
        self.depth_image = Some(depth_buffer);
        self.framebuffer = Some(framebuffer);
        self.readback_buffer = Some(readback_buffer);

        Ok(())
    }

    /// Upload static mesh geometry to device-local VRAM (accepts NumPy arrays zero-copy or Python lists).
    #[pyo3(signature = (positions, indices))]
    pub fn set_mesh(
        &mut self,
        positions: &Bound<'_, PyAny>,
        indices: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let pos_owned: Vec<f32>;
        let pos_ro: Option<PyReadonlyArray1<'_, f32>> = positions.extract().ok();
        let pos_slice: &[f32] = if let Some(ref arr) = pos_ro {
            if let Ok(s) = arr.as_slice() {
                s
            } else {
                pos_owned = positions.extract()?;
                &pos_owned
            }
        } else {
            pos_owned = positions.extract()?;
            &pos_owned
        };

        let idx_owned: Vec<u32>;
        let idx_ro: Option<PyReadonlyArray1<'_, u32>> = indices.extract().ok();
        let idx_slice: &[u32] = if let Some(ref arr) = idx_ro {
            if let Ok(s) = arr.as_slice() {
                s
            } else {
                idx_owned = indices.extract()?;
                &idx_owned
            }
        } else {
            idx_owned = indices.extract()?;
            &idx_owned
        };

        let num_vertices = pos_slice.len() / 3;
        if num_vertices == 0 || idx_slice.is_empty() {
            self.positions_buffer = None;
            self.indices_buffer = None;
            self.num_indices = 0;
            return Ok(());
        }

        let verts: &[PositionVertex] = bytemuck::cast_slice(&pos_slice[..num_vertices * 3]);

        // Staging buffers -> single DMA copy into PREFER_DEVICE VRAM for peak GPU bandwidth
        let pos_staging = Buffer::new_slice::<PositionVertex>(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::TRANSFER_SRC,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_HOST
                    | MemoryTypeFilter::HOST_SEQUENTIAL_WRITE,
                ..Default::default()
            },
            num_vertices as DeviceSize,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create pos staging buffer: {}", e))
        })?;
        pos_staging
            .write()
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to write pos staging: {}", e))
            })?
            .copy_from_slice(verts);

        let idx_staging = Buffer::new_slice::<u32>(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::TRANSFER_SRC,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_HOST
                    | MemoryTypeFilter::HOST_SEQUENTIAL_WRITE,
                ..Default::default()
            },
            idx_slice.len() as DeviceSize,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create idx staging buffer: {}", e))
        })?;
        idx_staging
            .write()
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to write idx staging: {}", e))
            })?
            .copy_from_slice(idx_slice);

        let vertex_buffer = Buffer::new_slice::<PositionVertex>(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::VERTEX_BUFFER | BufferUsage::TRANSFER_DST,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_DEVICE,
                ..Default::default()
            },
            num_vertices as DeviceSize,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create vertex buffer: {}", e))
        })?;

        let index_buffer = Buffer::new_slice::<u32>(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::INDEX_BUFFER | BufferUsage::TRANSFER_DST,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_DEVICE,
                ..Default::default()
            },
            idx_slice.len() as DeviceSize,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create index buffer: {}", e))
        })?;

        let mut builder = AutoCommandBufferBuilder::primary(
            &self.command_buffer_allocator,
            self.queue.queue_family_index(),
            CommandBufferUsage::OneTimeSubmit,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create upload cmd buffer: {}", e))
        })?;

        builder
            .copy_buffer(CopyBufferInfo::buffers(
                pos_staging.into_bytes(),
                vertex_buffer.clone().into_bytes(),
            ))
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to copy vertex buffer: {}", e))
            })?
            .copy_buffer(CopyBufferInfo::buffers(
                idx_staging.into_bytes(),
                index_buffer.clone().into_bytes(),
            ))
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to copy index buffer: {}", e))
            })?;

        let cmd = builder.build().map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to build upload cmd: {}", e))
        })?;

        sync::now(self.device.clone())
            .then_execute(self.queue.clone(), cmd)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to execute upload: {}", e))
            })?
            .then_signal_fence_and_flush()
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to flush upload: {}", e))
            })?
            .wait(None)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to wait upload: {}", e))
            })?;

        self.positions_buffer = Some(vertex_buffer);
        self.indices_buffer = Some(index_buffer);
        self.num_indices = idx_slice.len() as u32;

        Ok(())
    }

    /// Update scalar values in-place on the GPU without re-allocating buffers.
    #[pyo3(signature = (values))]
    pub fn set_scalars(&mut self, values: &Bound<'_, PyAny>) -> PyResult<()> {
        let val_ro: Option<PyReadonlyArray1<'_, f32>> = values.extract().ok();
        if let Some(ref arr) = val_ro {
            if let Ok(slice) = arr.as_slice() {
                return self.upload_scalars_slice(slice);
            }
        }
        let owned: Vec<f32> = values.extract()?;
        self.upload_scalars_slice(&owned)
    }

    /// Render using already-uploaded mesh & scalar buffers (zero buffer upload on camera drag/zoom).
    #[pyo3(signature = (mvp_matrix, min_val, max_val))]
    pub fn render_cached<'py>(
        &self,
        py: Python<'py>,
        mvp_matrix: [[f32; 4]; 4],
        min_val: f32,
        max_val: f32,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.execute_render(py, mvp_matrix, min_val, max_val)
    }

    /// Backward-compatible render_mesh: updates cached scalar buffer in-place and returns Python bytes.
    #[pyo3(signature = (values, mvp_matrix, min_val, max_val))]
    pub fn render_mesh<'py>(
        &mut self,
        py: Python<'py>,
        values: &Bound<'_, PyAny>,
        mvp_matrix: [[f32; 4]; 4],
        min_val: f32,
        max_val: f32,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.set_scalars(values)?;
        self.execute_render(py, mvp_matrix, min_val, max_val)
    }

    pub fn render_frame<'py>(
        &self,
        py: Python<'py>,
        _camera_matrix: Vec<f32>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let byte_len = (self.width as usize) * (self.height as usize) * 4;
        if self.framebuffer.is_none()
            || self.color_image.is_none()
            || self.readback_buffer.is_none()
            || byte_len == 0
        {
            return Ok(PyBytes::new_bound(py, &vec![0u8; byte_len]));
        }

        let framebuffer = self.framebuffer.as_ref().unwrap().clone();
        let image = self.color_image.as_ref().unwrap().clone();
        let readback = self.readback_buffer.as_ref().unwrap().clone();

        let vertex_buffer = Buffer::from_iter(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::VERTEX_BUFFER,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_HOST
                    | MemoryTypeFilter::HOST_SEQUENTIAL_WRITE,
                ..Default::default()
            },
            [
                PositionVertex {
                    position: [-0.5, -0.5, 0.0],
                },
                PositionVertex {
                    position: [0.5, -0.5, 0.0],
                },
                PositionVertex {
                    position: [0.0, 0.5, 0.0],
                },
            ],
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create vertex buffer: {}", e))
        })?;

        let scalar_buffer = Buffer::from_iter(
            self.allocator.clone(),
            BufferCreateInfo {
                usage: BufferUsage::VERTEX_BUFFER,
                ..Default::default()
            },
            AllocationCreateInfo {
                memory_type_filter: MemoryTypeFilter::PREFER_HOST
                    | MemoryTypeFilter::HOST_SEQUENTIAL_WRITE,
                ..Default::default()
            },
            [
                ScalarVertex { scalar: 0.0 },
                ScalarVertex { scalar: 0.5 },
                ScalarVertex { scalar: 1.0 },
            ],
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create scalar buffer: {}", e))
        })?;

        let viewport = Viewport {
            offset: [0.0, 0.0],
            extent: [self.width as f32, self.height as f32],
            depth_range: 0.0..=1.0,
        };
        let scissor = Scissor {
            offset: [0, 0],
            extent: [self.width, self.height],
        };
        let identity_pc = PushConstants {
            mvp: [
                [1.0, 0.0, 0.0, 0.0],
                [0.0, 1.0, 0.0, 0.0],
                [0.0, 0.0, 1.0, 0.0],
                [0.0, 0.0, 0.0, 1.0],
            ],
            min_val: 0.0,
            max_val: 1.0,
        };

        let mut builder = AutoCommandBufferBuilder::primary(
            &self.command_buffer_allocator,
            self.queue.queue_family_index(),
            CommandBufferUsage::OneTimeSubmit,
        )
        .map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to create command buffer: {}", e))
        })?;

        builder
            .begin_render_pass(
                RenderPassBeginInfo {
                    clear_values: vec![Some([0.1, 0.2, 0.3, 1.0].into()), Some(1f32.into())],
                    ..RenderPassBeginInfo::framebuffer(framebuffer)
                },
                SubpassBeginInfo {
                    contents: SubpassContents::Inline,
                    ..Default::default()
                },
            )
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to begin render pass: {}", e))
            })?
            .set_viewport(0, [viewport].into_iter().collect())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to set viewport: {}", e))
            })?
            .set_scissor(0, [scissor].into_iter().collect())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to set scissor: {}", e))
            })?
            .bind_pipeline_graphics(self.pipeline.clone())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind pipeline: {}", e))
            })?
            .push_constants(self.pipeline.layout().clone(), 0, identity_pc)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to push constants: {}", e))
            })?
            .bind_vertex_buffers(0, vertex_buffer)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind vertices: {}", e))
            })?
            .bind_vertex_buffers(1, scalar_buffer)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to bind scalars: {}", e))
            })?
            .draw(3, 1, 0, 0)
            .map_err(|e| PyErr::new::<PyRuntimeError, _>(format!("Failed to draw: {}", e)))?;

        builder
            .end_render_pass(Default::default())
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to end render pass: {}", e))
            })?
            .copy_image_to_buffer(CopyImageToBufferInfo::image_buffer(image, readback.clone()))
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to copy image to buffer: {}", e))
            })?;

        let command_buffer = builder.build().map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to build command buffer: {}", e))
        })?;

        let future = sync::now(self.device.clone())
            .then_execute(self.queue.clone(), command_buffer)
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to execute command buffer: {}", e))
            })?
            .then_signal_fence_and_flush()
            .map_err(|e| {
                PyErr::new::<PyRuntimeError, _>(format!("Failed to flush future: {}", e))
            })?;

        py.allow_threads(|| future.wait(None)).map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to wait on future: {}", e))
        })?;

        let buffer_content = readback.read().map_err(|e| {
            PyErr::new::<PyRuntimeError, _>(format!("Failed to read buffer: {}", e))
        })?;
        Ok(PyBytes::new_bound(py, &buffer_content))
    }
}
