import asyncio

from communication.socket_manager import SocketManager
from consensus.client import Client
from consensus.server import Server
from events.event_manager import EventManager
from experiments.metrics_collector import MetricsCollector


class Node:
    """Nó participante do algoritmo

    Coordena o ciclo de vida do processo, mantém estado das rodadas e 
    conjuntos de processos corretos e falhos, delega produção/disseminação
    ao Client (Produtor) e consumo/tratamento de eventos ao Server (Consumidor).
    """

    def __init__(
        self,
        process_id,
        initial_value,
        peers,
        total_nodes,
        total_rounds,
        mode=1,
        configured_failures=0,
        port=5000,
        detection_timeout=1.5,
        round_idle_timeout=0.35,
        ping_timeout=0.5,
        startup_delay=0.8,
        metrics_dir="results/metrics",
    ):
        if mode not in (1, 2):
            raise ValueError("Modo inválido: use 1 (sem falhas) ou 2 (com falhas).")
        if total_nodes < 2:
            raise ValueError("O número de processos deve ser pelo menos 2.")
        if total_rounds < 1:
            raise ValueError("O número total de rodadas deve ser pelo menos 1.")
        if mode == 1 and configured_failures != 0:
            raise ValueError("Modo 1 não aceita processos com falha.")
        if mode == 2 and (configured_failures < 1 or configured_failures >= total_nodes):
            raise ValueError(
                "No Modo 2, a quantidade de falhas deve estar entre 1 e total_nodes - 1."
            )

        self.process_id = process_id
        self.values = {initial_value}
        
        # Lista de pares ativos 
        self.peers = {
            int(pid): ip
            for pid, ip in peers.items()
            if int(pid) != process_id
        }

        self.correct_processes = set(self.peers.keys()) | {process_id}
        self.failed_processes = set()
        self.total_nodes = total_nodes

        self.mode = mode
        self.configured_failures = configured_failures
        self.current_round = 1
        self.total_rounds = total_rounds

        self.detection_timeout = detection_timeout
        self.round_idle_timeout = round_idle_timeout
        self.ping_timeout = ping_timeout
        self.startup_delay = startup_delay

        self.decision = None
        self.success = False
        self._finished_event = asyncio.Event()

        self.event_manager = EventManager()
        self.metrics = MetricsCollector(process_id, output_dir=metrics_dir)

        self.client = Client(self)
        self.server = Server(self)
        
        # Mantém compatibilidade com communication/socket_manager.py
        self.message_handler = self.server
        self.socket_manager = SocketManager(self, port)

        self.event_manager.subscribe("NODE_STARTED", self.on_node_started)
        self.event_manager.subscribe("ROUND_STARTED", self.on_round_started_log)
        self.event_manager.subscribe("ROUND_COMPLETED", self.on_round_completed)

    def get_correct_peers(self):
        """Retorna IDs dos vizinhos atualmente considerados corretos."""
        return self.correct_processes - {self.process_id}

    def mark_process_failed(self, process_id):
        """Remove o processo falho dos pares ativos e decrementa total_nodes."""
        if process_id in self.failed_processes or process_id == self.process_id:
            return False

        self.failed_processes.add(process_id)
        self.correct_processes.discard(process_id)
        self.peers.pop(process_id, None)
        self.total_nodes = max(1, self.total_nodes - 1)
        return True

    async def on_node_started(self, _data):
        """Inicia a primeira rodada"""
        await self.event_manager.publish("ROUND_STARTED", {"round": self.current_round})

    async def on_round_started_log(self, data):
        """Registra o início da rodada no log para monitoramento externo."""
        print(f"[P{self.process_id}] ROUND_STARTED {data['round']}", flush=True)

    async def on_round_completed(self, data):
        """Avança para a próxima rodada ou finaliza o consenso ao término das rodadas."""
        completed_round = data["round"]
        if completed_round != self.current_round or self._finished_event.is_set():
            return

        if self.current_round < self.total_rounds:
            self.current_round += 1
            await self.event_manager.publish("ROUND_STARTED", {"round": self.current_round})
            return

        self.decision = min(self.values)
        self.success = True
        await self.event_manager.publish(
            "CONSENSUS_REACHED",
            {"decision": self.decision, "rounds": self.current_round},
        )
        print(f"[P{self.process_id}] Decisão final: {self.decision}", flush=True)
        self._finished_event.set()

    async def run(self):
        """Inicializa rede, barramento de eventos e aguarda a conclusão do consenso."""
        print(f"[P{self.process_id}] Iniciando com valor {sorted(self.values)}", flush=True)

        await self.socket_manager.start()
        await self.event_manager.start()

        try:
            if self.startup_delay > 0:
                await asyncio.sleep(self.startup_delay)

            await self.event_manager.publish("NODE_STARTED")
            await self._finished_event.wait()

            self.metrics.save(
                self.decision,
                self.current_round if self.success else max(0, self.current_round - 1),
                self.success,
            )
        finally:
            self.server.cancel_monitor()
            await self.event_manager.stop()
            self.socket_manager.close()

        return self.decision