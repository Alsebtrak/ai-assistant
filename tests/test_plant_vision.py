import io
import json

from PIL import Image

from app import plant_vision


def test_parse_existing_plant_check():
    raw = json.dumps(
        {
            "existing_code": "p04",
            "candidates": ["P01", "P04", "P99"],
            "trend": "worse",
            "assessment": "Края листьев сухие",
            "issues": ["сухие края"],
            "recommendations": "Поставить увлажнитель",
        }
    )
    result = plant_vision.parse_analysis(raw, ["P04", "P01"], has_previous=True)
    assert result["existing_code"] == "P04"
    assert result["candidates"] == ["P04", "P01"]
    assert result["trend"] == "worse"
    assert result["issues"] == ["сухие края"]


def test_unknown_code_becomes_new_plant():
    raw = json.dumps(
        {
            "existing_code": "P99",
            "candidates": ["P16", "P01"],
            "name": "Monstera deliciosa",
            "profile": "tropical_aroid",
            "confidence": "high",
            "care": "Яркий рассеянный свет",
            "rules": {
                "dry_depth_cm": 3,
                "interval": {"summer": 7, "winter": 12},
                "water": "обильно",
                "never": "залив",
            },
            "assessment": "Здоровое",
            "trend": "worse",
            "issues": [],
            "recommendations": "Поливать реже",
        }
    )
    result = plant_vision.parse_analysis(raw, ["P04", "P16"])
    assert result["existing_code"] is None
    assert result["candidates"] == ["P16"]
    assert result["name"] == "Monstera deliciosa"
    assert result["rules"]["interval"] == {"summer": 7, "winter": 12}
    assert result["trend"] == "first"
    assert result["rules"]["feed"]["dose"] == 0.5


def test_normalize_rules_clamps_and_falls_back():
    rules = plant_vision.normalize_rules(
        {
            "dry_depth_cm": 500,
            "interval": {"summer": 0, "winter": "abc"},
            "trigger_only": True,
            "months_allowed": [],
            "feed": {"dose": 5},
        },
        None,
    )
    assert rules["dry_depth_cm"] == 99
    assert rules["interval"] == {"summer": 1, "winter": 10}
    assert "trigger_only" not in rules
    assert rules["feed"]["dose"] == 1.0


def test_parse_assessment_defaults():
    result = plant_vision.parse_assessment(
        '```json\n{"trend": "strange", "assessment": "ok", "issues": "x"}\n```'
    )
    assert result["trend"] == "same"
    assert result["issues"] == []


def test_build_reference_sheet():
    buffer = io.BytesIO()
    Image.new("RGB", (50, 50), "green").save(buffer, format="JPEG")
    data = buffer.getvalue()
    sheet = plant_vision.build_reference_sheet([("P01", data), ("P16", data)])
    assert sheet is not None
    assert sheet.startswith(b"\xff\xd8")
    assert plant_vision.build_reference_sheet([]) is None
