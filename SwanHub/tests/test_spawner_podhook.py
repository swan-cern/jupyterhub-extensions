"""
Unit tests for swangpupodhookhandler.py
"""

from unittest.mock import AsyncMock, Mock, patch

from kubernetes_asyncio.client.models import V1Pod, V1PodSpec
from swanhub.spawner.podhookhandler import SwanGPUPodHookHandler
from swanhub.spawner.podhookhandler.swaneospodhookhandler import SwanEosPodHookHandler

GIB = 1024**3
HIGH_MEM_NODE_SELECTOR = {"nvidia.com/gpu.present": "true"}


class TestHighMemNodeSelector:
    """Test suite for the node selector of high-memory sessions"""

    async def _get_node_selector(self, *, mem_limit, threshold=32 * GIB, gpu="none", node_selector=None):
        """Run the pod hook for a session and return the node selector of its pod"""
        spawner = Mock(
            gpu="gpu",
            user_options={"gpu": gpu},
            mem_limit=mem_limit,
            high_mem_threshold=threshold,
            high_mem_node_selector=HIGH_MEM_NODE_SELECTOR,
        )
        pod = V1Pod(spec=V1PodSpec(containers=[], node_selector=node_selector))
        with (
            patch.object(SwanEosPodHookHandler, "get_swan_user_pod", AsyncMock()),
            patch.object(SwanGPUPodHookHandler, "_modify_pod_for_gpu", AsyncMock()),
        ):
            pod = await SwanGPUPodHookHandler(spawner, pod).get_swan_user_pod()
        return pod.spec.node_selector

    async def test_disabled_without_threshold(self):
        """Test that no node selector is added when high_mem_threshold is not set"""
        assert not await self._get_node_selector(mem_limit=32 * GIB, threshold=None)

    async def test_below_threshold(self):
        """Test that no node selector is added below high_mem_threshold"""
        assert not await self._get_node_selector(mem_limit=16 * GIB)

    async def test_at_threshold(self):
        """Test that the node selector is merged into a copy of the existing one at high_mem_threshold"""
        existing = {"existing": "label"}
        node_selector = await self._get_node_selector(mem_limit=32 * GIB, node_selector=existing)
        assert node_selector == {"existing": "label", **HIGH_MEM_NODE_SELECTOR}
        assert existing == {"existing": "label"}

    async def test_gpu_session(self):
        """Test that no node selector is added to a session with a GPU"""
        assert not await self._get_node_selector(mem_limit=32 * GIB, gpu="Tesla T4")
