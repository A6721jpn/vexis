from pathlib import Path

import analysis_helpers as helpers
from src.mesh_gen.config import MeshGenConfig
from src.mesh_gen_experimental.config import ExperimentalMeshGenConfig
from src.mesh_gen_experimental.robust_ring_mesh import _parse_warning_counts


def test_solver_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(helpers, "BASE_DIR", str(tmp_path))
    config = tmp_path / "config" / "config.yaml"
    config.parent.mkdir()
    bundled = tmp_path / "solver" / "febio4.exe"
    bundled.parent.mkdir()
    bundled.touch()
    external = tmp_path / "external.exe"
    external.touch()
    monkeypatch.setenv("FEBIO_PATH", str(external))
    config.write_text('analysis: {febio_path: ""}')
    assert helpers.get_solver_status() == ("Embedded", True)
    assert helpers._solver_candidates()[0] == str(bundled)
    config.write_text("analysis: {febio_path: ./external.exe}")
    assert helpers.get_solver_status() == ("External", True)
    assert helpers._solver_candidates(str(external))[:2] == [str(external), str(bundled)]
    bundled.unlink()
    assert helpers._solver_candidates()[0] == str(external)


def test_mesh_defaults_and_singular_diagnostics():
    config = Path(__file__).resolve().parents[1] / "config"
    assert MeshGenConfig.from_yaml(config / "config.yaml").output_format == "vtk"
    ExperimentalMeshGenConfig.from_yaml(config / "config_mesh_experimental.yaml")
    line = "Face 12, singular node 42, failed to assign to irregular vertex"
    count, _, faces, nodes = _parse_warning_counts([line, line])
    assert (count, faces, nodes) == (2, {12: 2}, {(12, 42): 2})
