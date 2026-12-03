import asyncio
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from communication.message import Message
from consensus.node import Node
from events.event_manager import EventManager
from experiments.failure_injector import FailureInjector, validate_experiment_config
import main as main_module


def load_network_manager():
    nm_path = PROJECT_ROOT / "mininet" / "network_manager.py"
    spec = importlib.util.spec_from_file_location("network_manager", nm_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VirtualTransport(asyncio.DatagramTransport):
    """Transporte UDP em memória para exercitar o SocketManager preservado."""

    def __init__(self, network, src_ip, port):
        super().__init__()
        self.network = network
        self.src_ip = src_ip
        self.port = port
        self._closed = False

    def sendto(self, data, addr=None):
        if self._closed or addr is None:
            return
        dest_ip, dest_port = addr
        self.network.deliver(self.src_ip, dest_ip, dest_port, bytes(data))

    def close(self):
        self._closed = True
        self.network.unregister(self.src_ip, self.port)

    def is_closing(self):
        return self._closed


class VirtualNetwork:
    """Simula a entrega de datagramas entre os UDPReceivers reais dos nós."""

    def __init__(self):
        self.endpoints = {}
        self.crashed_ips = set()
        self.sent_packets = []

    def register(self, ip, port, protocol):
        self.endpoints[(ip, port)] = protocol

    def unregister(self, ip, port):
        self.endpoints.pop((ip, port), None)

    def crash_node(self, ip):
        self.crashed_ips.add(ip)

    def deliver(self, src_ip, dest_ip, dest_port, data):
        if src_ip in self.crashed_ips:
            return
        self.sent_packets.append((src_ip, dest_ip, Message.deserialize(data)))
        if dest_ip in self.crashed_ips:
            return
        protocol = self.endpoints.get((dest_ip, dest_port))
        if protocol is not None:
            loop = asyncio.get_running_loop()
            loop.call_soon(protocol.datagram_received, data, (src_ip, dest_port))

    def make_create_datagram_endpoint(self, node_ip):
        network = self

        async def _create_datagram_endpoint(protocol_factory, local_addr=None, **_kwargs):
            port = local_addr[1]
            protocol = protocol_factory()
            transport = VirtualTransport(network, node_ip, port)
            network.register(node_ip, port, protocol)
            protocol.connection_made(transport)
            return transport, protocol

        return _create_datagram_endpoint


class EventManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_pubsub_async_and_sync_handlers(self):
        em = EventManager()
        received = []

        async def async_handler(data):
            received.append(("async", data))

        def sync_handler(data):
            received.append(("sync", data))

        em.subscribe("TEST_EVENT", async_handler)
        em.subscribe("TEST_EVENT", sync_handler)
        await em.start()
        await em.publish("TEST_EVENT", {"v": 42})
        em.publish_nowait("TEST_EVENT", {"v": 99})
        await em.stop()

        self.assertEqual(
            received,
            [
                ("async", {"v": 42}),
                ("sync", {"v": 42}),
                ("async", {"v": 99}),
                ("sync", {"v": 99}),
            ],
        )


class NeighborControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_neighbor_dissemination_and_no_redundant_retransmission(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            peers = {1: "10.0.0.1", 2: "10.0.0.2", 3: "10.0.0.3", 4: "10.0.0.4"}
            node = Node(
                process_id=1,
                initial_value=10,
                peers=peers,
                total_nodes=4,
                total_rounds=3,
                mode=1,
                metrics_dir=tmp_dir,
            )

            sent_log = []

            async def fake_send(data, destination):
                sent_log.append((destination, Message.deserialize(data)))

            node.socket_manager.send = fake_send

            await node.event_manager.start()
            try:
                # Rodada 1: envia valor inicial {10} para P2, P3 e P4.
                await node.event_manager.publish("ROUND_STARTED", {"round": 1})
                await asyncio.sleep(0.05)

                self.assertEqual(len(sent_log), 3)
                self.assertEqual({d for d, _ in sent_log}, {"10.0.0.2", "10.0.0.3", "10.0.0.4"})
                self.assertTrue(all(m.values == [10] for _, m in sent_log))

                # Recebe duplicado 10 de P3 e novo valor 99 de P2 (P4 ainda não respondeu R1).
                sent_log.clear()
                await node.server.handle(Message(sender=3, round_number=1, values=[10]).serialize())
                await node.server.handle(Message(sender=2, round_number=1, values=[99]).serialize())
                await asyncio.sleep(0.05)

                # Ainda na R1, nada foi retransmitido ao receber 10 duplicado.
                self.assertEqual(sent_log, [])

                # Quando P4 responde R1 com [40], o barramento dispara ROUND_COMPLETED(1) -> ROUND_STARTED(2).
                await node.server.handle(Message(sender=4, round_number=1, values=[40]).serialize())
                await asyncio.sleep(0.05)

                # Na R2:
                # - 10 não é reenviado a nenhum vizinho
                # - 99 vai apenas para P3 e P4 (P2 já conhece 99)
                # - 40 vai apenas para P2 e P3 (P4 já conhece 40)
                by_dest = {dest: msg.values for dest, msg in sent_log}
                self.assertEqual(by_dest, {
                    "10.0.0.2": [40],
                    "10.0.0.3": [40, 99],
                    "10.0.0.4": [99],
                })

                # Se a rodada 3 iniciar sem novos valores, nenhuma mensagem é transmitida.
                sent_log.clear()
                await node.event_manager.publish("ROUND_STARTED", {"round": 3})
                await asyncio.sleep(0.05)
                self.assertEqual(sent_log, [])
            finally:
                node.server.cancel_monitor()
                await node.event_manager.stop()


class ConsensusEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def _run_virtual_cluster(
        self,
        n,
        rounds,
        mode=1,
        failures=0,
        crash_ids=None,
        startup_delays=None,
        detection_timeout=0.35,
        round_idle_timeout=0.15,
        ping_timeout=0.2,
    ):
        crash_ids = set(crash_ids or [])
        startup_delays = startup_delays or {}
        network = VirtualNetwork()
        peers = {i: f"10.0.0.{i}" for i in range(1, n + 1)}

        with tempfile.TemporaryDirectory() as tmp_dir:
            nodes = {}
            for i in range(1, n + 1):
                nodes[i] = Node(
                    process_id=i,
                    initial_value=i * 10,
                    peers=peers,
                    total_nodes=n,
                    total_rounds=rounds,
                    mode=mode,
                    configured_failures=failures,
                    port=5000,
                    detection_timeout=detection_timeout,
                    round_idle_timeout=round_idle_timeout,
                    ping_timeout=ping_timeout,
                    startup_delay=startup_delays.get(i, 0.02),
                    metrics_dir=tmp_dir,
                )

            loop = asyncio.get_running_loop()

            async def run_node(node):
                if node.process_id in crash_ids:
                    network.crash_node(peers[node.process_id])
                    return None
                with patch.object(
                    loop,
                    "create_datagram_endpoint",
                    side_effect=network.make_create_datagram_endpoint(peers[node.process_id]),
                ):
                    return await node.run()

            results = await asyncio.gather(*(run_node(nodes[i]) for i in range(1, n + 1)))
            return nodes, results, network

    async def test_mode1_no_failures_respects_rounds_and_reduces_messages(self):
        nodes, results, _ = await self._run_virtual_cluster(n=5, rounds=4, mode=1)

        self.assertEqual(results, [10, 10, 10, 10, 10])
        for i in range(1, 6):
            self.assertEqual(nodes[i].current_round, 4)
            self.assertTrue(nodes[i].success)
            self.assertEqual(nodes[i].failed_processes, set())
            # 4 mensagens na R1 + 4 mensagens na R2 + 0 na R3 + 0 na R4 = 8 (em vez de 16).
            self.assertEqual(nodes[i].metrics.messages_sent, 8)

    async def test_future_round_messages_are_buffered_not_discarded(self):
        # P1 inicia 0.25s depois de P2..P4; P2..P4 avançam para a R2 antes de P1 sair da R1.
        nodes, results, _ = await self._run_virtual_cluster(
            n=4,
            rounds=2,
            mode=1,
            startup_delays={1: 0.25, 2: 0.01, 3: 0.01, 4: 0.01},
        )
        self.assertEqual(results, [10, 10, 10, 10])
        for i in range(1, 5):
            self.assertTrue(nodes[i].success)
            self.assertEqual(nodes[i].current_round, 2)

    async def test_mode2_configurable_failures_detects_crash_and_updates_peers(self):
        # P1 falha; sobreviventes P2..P5 removem P1 de peers/total_nodes e decidem 20.
        nodes, results, _ = await self._run_virtual_cluster(
            n=5,
            rounds=3,
            mode=2,
            failures=1,
            crash_ids={1},
        )

        self.assertIsNone(results[0])
        self.assertEqual(results[1:], [20, 20, 20, 20])
        for i in range(2, 6):
            self.assertTrue(nodes[i].success)
            self.assertEqual(nodes[i].current_round, 3)
            self.assertEqual(nodes[i].failed_processes, {1})
            self.assertNotIn(1, nodes[i].peers)
            self.assertEqual(nodes[i].total_nodes, 4)

    async def test_mode2_multiple_failures_converges(self):
        nodes, results, _ = await self._run_virtual_cluster(
            n=5,
            rounds=3,
            mode=2,
            failures=2,
            crash_ids={1, 3},
        )

        self.assertIsNone(results[0])
        self.assertIsNone(results[2])
        for i in (2, 4, 5):
            self.assertEqual(nodes[i].decision, 20)
            self.assertEqual(nodes[i].failed_processes, {1, 3})
            self.assertEqual(nodes[i].total_nodes, 3)

    async def test_mode2_slow_alive_node_is_not_falsely_marked_failed(self):
        # P3 demora mais que detection_timeout para iniciar, mas responde PONG e conclui.
        nodes, results, _ = await self._run_virtual_cluster(
            n=4,
            rounds=2,
            mode=2,
            failures=1,
            crash_ids={4},
            startup_delays={1: 0.01, 2: 0.01, 3: 0.45},
            detection_timeout=0.2,
            ping_timeout=0.2,
        )
        self.assertIsNone(results[3])
        self.assertEqual(results[:3], [10, 10, 10])
        for i in (1, 2, 3):
            self.assertEqual(nodes[i].failed_processes, {4})
            self.assertIn(3, nodes[i].correct_processes)


class ValidationAndCLITests(unittest.TestCase):
    def test_validate_experiment_config_modes(self):
        self.assertEqual(validate_experiment_config(1, 5, 3, 0), 0)
        self.assertEqual(validate_experiment_config(2, 5, 3, 2), 2)

        with self.assertRaises(ValueError):
            validate_experiment_config(3, 5, 3, 0)
        with self.assertRaises(ValueError):
            validate_experiment_config(1, 5, 3, 1)
        with self.assertRaises(ValueError):
            validate_experiment_config(2, 5, 3, 0)
        with self.assertRaises(ValueError):
            validate_experiment_config(2, 5, 3, 5)
        with self.assertRaises(ValueError):
            validate_experiment_config(1, 1, 3, 0)
        with self.assertRaises(ValueError):
            validate_experiment_config(1, 5, 0, 0)

    def test_failure_injector_selection(self):
        injector = FailureInjector(fail_count=2, seed=7)
        selected = injector.select_nodes(5)
        self.assertEqual(len(selected), 2)
        self.assertTrue(all(1 <= pid <= 5 for pid in selected))

    def test_main_and_network_manager_parsers(self):
        parser = main_module.build_parser()
        args = parser.parse_args(
            [
                "--id", "1",
                "--value", "10",
                "--peers", '{"1":"10.0.0.1","2":"10.0.0.2"}',
                "--n", "2",
                "--rounds", "3",
                "--mode", "2",
                "--failures", "1",
            ]
        )
        main_module.validate_args(args)

        nm = load_network_manager()
        nm_parser = nm.build_parser()
        nm_args = nm_parser.parse_args(
            ["--mode", "1", "--processes", "4", "--rounds", "2"]
        )
        self.assertEqual(nm.resolve_configuration(nm_args), (1, 4, 2, 0))


if __name__ == "__main__":
    unittest.main()
