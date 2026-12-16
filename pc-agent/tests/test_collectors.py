import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import lighting, workloads
from app.collectors import _cpu_temperature, collect_status
from app.usage import collect_usage


class CollectorTests(unittest.TestCase):
    def test_status_shape_survives_optional_sensor_failures(self) -> None:
        status = collect_status()

        self.assertTrue(status["pc_online"])
        self.assertRegex(status["time"], r"^\d{2}:\d{2}$")
        self.assertIn("cpu", status)
        self.assertIn("ram", status)
        self.assertIn("network", status)
        self.assertIn("connected", status["network"])
        self.assertEqual(status["ai_usage"]["enabled"], False)

    def test_cpu_temperature_prefers_cpu_package_over_board_sensor(self) -> None:
        sensors = {
            "acpitz": [SimpleNamespace(label="", current=16.8)],
            "nvme": [SimpleNamespace(label="Composite", current=38.9)],
            "k10temp": [SimpleNamespace(label="Tccd1", current=34.6), SimpleNamespace(label="Tctl", current=51.0)],
        }
        with patch("app.collectors.psutil.sensors_temperatures", return_value=sensors, create=True):
            self.assertEqual(_cpu_temperature(), 51.0)

    def test_basalt_summary_reports_cache_hit_and_expert_residency(self) -> None:
        # Basalt 0.7.3 /metrics 모양(실제 응답에서 줄임)
        replies = {
            "/health": {"status": "ok", "model": "qwen4", "loaded": True, "loading": False},
            "/v1/status": {},
            "/metrics": {
                "live": {"state": "decode", "tok_s": 182.4, "slots": {"active": 1, "total": 1}, "queued": 0},
                "totals": {"requests": 72, "prompt": 75474, "reused": 58084},
                "engine": {"expert_total": 10240, "spill": {"experts": 302, "total": 10240}, "vram_free_mib": 771},
                "experts_map": {"tier": [0, 2, 3, 0], "recent": [0, 12.5, 25.0, None]},
                "history": {"tok_s": [None, 120.0, 182.4]},
                "requests": [{"finished_at": 100}, {"started_at": 250}],
            },
        }
        with patch.object(workloads, "_get", side_effect=lambda _base, path, timeout=1.5: replies[path]):
            summary = workloads.basalt_status()
        self.assertEqual(summary["state"], "busy")
        self.assertEqual(summary["cache_hit"], 77.0)            # 58084 / 75474
        self.assertEqual(summary["experts_gpu"], 97.1)          # (10240 - 302) / 10240
        self.assertEqual(summary["tiers"], "0230")
        self.assertEqual(summary["heat"], "0490")               # 가장 많이 쓴 전문가를 9로(12.5/25*9=4.5 → 4)
        self.assertEqual(summary["tok_history"], [120.0, 182.4])
        self.assertEqual(summary["last_request_at"], 250)

    def test_basalt_is_absent_when_server_is_down(self) -> None:
        with patch.object(workloads, "_get", return_value=None):
            self.assertIsNone(workloads.basalt_status())

    def test_lighting_apply_changes_every_part_and_keeps_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.json"
            config.write_text(json.dumps({
                "parts": {p: {"effect": "breathing", "color": "#ffffff", "brightness": 100, "speed": 50} for p in lighting.PARTS},
                "overheat": {"enabled": True}, "schedules": [{"enabled": True, "start": "00:00", "end": "09:00", "action": "off"}],
            }))
            with patch.object(lighting, "CONFIG", config), patch.object(lighting, "STATUS", Path(folder) / "status.json"):
                result = lighting.apply("static", "#4FB8B0", 60)
                saved = json.loads(config.read_text())
                self.assertEqual({p["effect"] for p in saved["parts"].values()}, {"static"})
                self.assertEqual(saved["parts"]["gpu"], {"effect": "static", "color": "#4fb8b0", "brightness": 60, "speed": 50})
                self.assertEqual(saved["overheat"], {"enabled": True})
                self.assertEqual(result["schedules"], [{"start": "00:00", "end": "09:00", "action": "off"}])
                self.assertFalse(result["running"])          # status.json이 없으면 데몬이 안 도는 것으로 본다
                for bad in (("blink", None, None), ("static", "red", None), ("static", None, 101)):
                    with self.assertRaises(ValueError):
                        lighting.apply(*bad)
                self.assertEqual(json.loads(config.read_text()), saved)   # 잘못된 요청은 파일을 바꾸지 않는다

    def test_usage_is_opt_in(self) -> None:
        with patch.dict(os.environ, {"FLIP5_ENABLE_USAGE": "0"}, clear=False):
            self.assertEqual(collect_usage(), {"enabled": False, "providers": {}})


if __name__ == "__main__":
    unittest.main()
