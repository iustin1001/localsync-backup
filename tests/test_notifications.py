import json

from app.notifications import StorageAlertService, send_telegram_message


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return b'{"ok":true,"result":{"message_id":1}}'


def test_telegram_sender_posts_bot_api_json() -> None:
    captured = {}

    def opener(request, *, timeout):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data)
        captured["timeout"] = timeout
        return FakeResponse()

    result = send_telegram_message(
        "123:token", "-100123", "LocalSync alert", opener=opener
    )

    assert result["ok"] is True
    assert captured["url"].endswith("/bot123:token/sendMessage")
    assert captured["body"] == {"chat_id": "-100123", "text": "LocalSync alert"}


def test_storage_alert_service_sends_only_transitions_and_recovery() -> None:
    warning = {
        "devices": [
            {
                "key": "disk:2",
                "name": "Example SSD",
                "roots": ["C:\\"],
                "own_alert_level": "warning",
                "own_alerts": [
                    {"message": "Temperature reached the configured warning threshold."}
                ],
                "physical_disks": [],
            }
        ]
    }
    healthy = {
        "devices": [
            {
                "key": "disk:2",
                "name": "Example SSD",
                "roots": ["C:\\"],
                "own_alert_level": "healthy",
                "own_alerts": [],
                "physical_disks": [],
            }
        ]
    }

    class FakeDatabase:
        def get_telegram_settings(self, *, include_token=False):
            settings = {
                "enabled": True,
                "chat_id": "42",
                "notify_storage_alerts": True,
                "notify_recovery": True,
            }
            if include_token:
                settings["bot_token"] = "123:token"
            return settings

        def get_settings(self):
            return {}

        def list_groups(self):
            return []

    class FakeDashboard:
        def __init__(self):
            self.snapshot_value = warning

        def snapshot(self, _groups, *, thresholds, force):
            assert force is True
            assert thresholds["storage_temperature_warning_c"] == 55
            return self.snapshot_value

    deliveries = []
    dashboard = FakeDashboard()
    service = StorageAlertService(
        FakeDatabase(),
        dashboard,
        sender=lambda token, chat_id, text: deliveries.append((token, chat_id, text)),
    )

    assert service.check_once() is True
    assert service.check_once() is False
    dashboard.snapshot_value = healthy
    assert service.check_once() is True
    assert len(deliveries) == 2
    assert "WARNING" in deliveries[0][2]
    assert "RECOVERED" in deliveries[1][2]
