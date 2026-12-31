import felupe as fe
import meshio
import numpy as np
import pytest


def test_inp_writer_does_not_pass_binary_kwarg(monkeypatch):
    from src.mesh_gen import utils

    calls = []

    class DummyMesh:
        def as_meshio(self):
            return meshio.Mesh(
                np.zeros((8, 3), dtype=float),
                [("hexahedron", np.array([[0, 1, 2, 3, 4, 5, 6, 7]], dtype=int))],
            )

    def fake_write(path, mesh, **kwargs):
        calls.append((path, mesh, kwargs))
        assert "binary" not in kwargs
        assert kwargs["file_format"] == "abaqus"

    monkeypatch.setattr(utils.meshio, "write", fake_write)

    utils.save_mesh_with_optional_quadratic(DummyMesh(), "temp/sample.inp", 1)

    assert calls == [("temp/sample.inp", calls[0][1], {"file_format": "abaqus"})]


@pytest.mark.parametrize("fmt", ["inp", "vtk", "msh"])
def test_shared_elevation(monkeypatch, fmt, tmp_path):
    from types import SimpleNamespace
    from src.mesh_gen import utils

    calls = []
    monkeypatch.setattr(utils, "_build_output_meshio", lambda *args: calls.append(args))
    outputs = []
    monkeypatch.setattr(utils.meshio, "write", lambda path, *a, **kw: outputs.append(path))
    cfg = SimpleNamespace(output_format=fmt, mesh_dimension=2)
    base = str(tmp_path / "part")
    utils.save_generated_mesh(None, base + ".vtk", cfg)
    assert len(calls) == 1
    assert outputs == [base + ".vtk", base + ".msh"] + ([base + ".inp"] if fmt == "inp" else [])


def test_quadratic_inp_export_writes_abaqus_hex20(tmp_path):
    from src.mesh_gen import utils

    points = np.array(
        [
            [0, 0, 0],
            [1, 0, 0],
            [1, 1, 0],
            [0, 1, 0],
            [0, 0, 1],
            [1, 0, 1],
            [1, 1, 1],
            [0, 1, 1],
        ],
        dtype=float,
    )
    cells = np.array([[0, 1, 2, 3, 4, 5, 6, 7]], dtype=int)
    mesh = fe.Mesh(points, cells, "hexahedron")
    out = tmp_path / "sample.inp"

    utils.save_mesh_with_optional_quadratic(mesh, str(out), 2)

    assert "*ELEMENT, TYPE=C3D20RH" in out.read_text(encoding="utf-8")
