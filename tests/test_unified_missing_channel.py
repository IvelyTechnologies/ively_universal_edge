from unittest.mock import Mock, patch

from agent.camera.camera_worker import CameraWorker, CameraWorkerManager
from agent.unified.runtime import UnifiedRuntime


def test_unified_builds_workers_for_all_configured_dvr_channels():
    sources = [
        {
            "type": "dvr",
            "path": f"site_dvr_ch{channel}",
            "dvr": {"channel": channel},
            "media": {"video_mode": "copy", "fps": 15},
        }
        for channel in range(1, 6)
    ]
    with patch("agent.unified.runtime.load_config", return_value={"sources": sources}), \
         patch("agent.unified.runtime.build_dvr_urls", return_value=["rtsp://input/test"]), \
         patch("agent.unified.runtime.redacted_dvr_urls", return_value=["rtsp://input/test"]):
        workers = UnifiedRuntime(Mock()).build_worker_configs()

    assert [worker["stream_name"] for worker in workers] == [
        f"site_dvr_ch{channel}" for channel in range(1, 6)
    ]


def test_exited_worker_retries_without_restarting_healthy_worker():
    manager = CameraWorkerManager()
    missing = Mock(is_running=False)
    missing.restart.return_value = True
    healthy = Mock(is_running=True)
    healthy.is_healthy.return_value = True
    manager._workers = {"missing": missing, "healthy": healthy}

    assert manager.health_check_all() == {"missing": "restarted"}
    missing.restart.assert_called_once()
    healthy.restart.assert_not_called()


def test_failed_dvr_candidate_advances_to_next_candidate():
    worker = CameraWorker("dvr", "ffmpeg first", ffmpeg_cmds=["ffmpeg first", "ffmpeg second"])
    worker._last_run_uptime = 3
    with patch.object(worker, "stop"), patch.object(worker, "start", return_value=True), \
         patch("agent.camera.camera_worker.time.sleep"):
        assert worker.restart()
    assert worker.ffmpeg_cmd == "ffmpeg second"
