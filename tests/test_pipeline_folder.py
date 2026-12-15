import json


def test_pipeline_can_load_an_earlier_folder(tmp_path):
    import pipeline
    data = json.loads((pipeline.EXAMPLES / "dual_rail.json").read_text(encoding="utf-8"))
    (tmp_path / "spec.json").write_text(json.dumps(data["spec"]), encoding="utf-8")
    (tmp_path / "plan.json").write_text(json.dumps(data["plan"]), encoding="utf-8")
    name, request, spec, plan = pipeline.load_folder(str(tmp_path))
    assert name == tmp_path.name and spec.summary == request and plan
