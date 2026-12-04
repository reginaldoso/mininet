import asyncio
from collections import defaultdict

from communication.message import Message


class Server:
    """Componente Servidor (Consumidor)

    Recebe datagramas da camada de comunicação, trata eventos de rede e de
    rodada, bufferiza mensagens da rodada atual e rodadas futuras e detecta
    falhas quando a simulação é executada no Modo 2.
    """

    def __init__(self, node):
        self.node = node
        self.received_from_round = defaultdict(set)
        
       
        self.pending_messages = defaultdict(list) # Buffer de mensagens por rodada
        self.pong_received = defaultdict(dict) # vizinhos que responderam as msgs ping de monitoramento
        self.disseminated_round = 0
        self._monitor_task = None
        self._pong_task = None
        self._last_activity_time = 0.0 # horário da última atividade.

        em = self.node.event_manager
        em.subscribe("ROUND_DISSEMINATED", self.on_round_disseminated)
        em.subscribe("PACKET_RECEIVED", self.on_packet_received)
        em.subscribe("ROUND_MONITOR_TIMEOUT", self.on_round_monitor_timeout)
        em.subscribe("PING_TIMEOUT", self.on_ping_timeout)
        em.subscribe("NODE_FAILURE", self.on_node_failure)

    async def handle(self, data):
        """Ponto de entrada chamado pelo SocketManager (UDPReceiver)."""
        try:
            message = Message.deserialize(data)
        except Exception as error:
            print(f"[P{self.node.process_id}] Erro ao deserializar mensagem: {error}")
            return

        if message.sender == self.node.process_id:
            return

        self.node.metrics.register_received()
        await self.node.event_manager.publish("PACKET_RECEIVED", {"message": message})

    async def on_round_disseminated(self, data):
        """Processa mensagens já bufferizadas da rodada e verifica conclusão."""
        round_number = data["round"]
        self.disseminated_round = round_number
        self._last_activity_time = asyncio.get_running_loop().time()

        buffered = self.pending_messages.pop(round_number, [])
        for message in buffered:
            await self._process_consensus_message(message)

        completed = await self._try_complete_round(round_number)
        if not completed:
            self._start_round_monitor(round_number)

    async def on_packet_received(self, data):
        """Reage à chegada de qualquer mensagem via EventManager."""
        message = data["message"]

        if message.event_type == "PING":
            await self._reply_pong(message)
            return

        if message.event_type == "PONG":
            self.pong_received[message.round_number][message.sender] = message.values
            return

        if message.round_number > self.node.current_round or self.disseminated_round < message.round_number:
            # Mensagem de rodada futura (ou antes da disseminação local): armazena no buffer.
            self.pending_messages[message.round_number].append(message)
            return

        await self._process_consensus_message(message)
        await self._try_complete_round(self.node.current_round)

    async def _process_consensus_message(self, message):
        """Atualiza o conjunto local de valores e sinaliza eventos derivados."""
        if message.sender in self.node.failed_processes:
            return

        self._last_activity_time = asyncio.get_running_loop().time()
        self.received_from_round[message.round_number].add(message.sender)

        # registra os valores já enviados por remetente na variável mark_known_by_neighbor
        self.node.client.mark_known_by_neighbor(message.sender, message.values)

        new_values = set(message.values) - self.node.values
        if new_values:
            self.node.values.update(new_values)
            await self.node.event_manager.publish(
                "VALUE_RECEIVED",
                {
                    "sender": message.sender,
                    "round": message.round_number,
                    "new_values": sorted(new_values),
                },
            )

        await self.node.event_manager.publish(
            "MESSAGE_RECEIVED",
            {
                "sender": message.sender,
                "round": message.round_number,
                "values": message.values,
            },
        )

    async def _try_complete_round(self, round_number):
        """Verifica se todos os processos corretos concluíram a rodada."""
        if round_number != self.node.current_round or self.disseminated_round < round_number:
            return False

        expected_peers = self.node.get_correct_peers()
        if expected_peers <= self.received_from_round[round_number]:
            self.cancel_monitor()
            await self.node.event_manager.publish("ROUND_COMPLETED", {"round": round_number})
            return True

        return False

    def _start_round_monitor(self, round_number):
        self.cancel_monitor()
        self._monitor_task = asyncio.create_task(self._monitor_round(round_number))

    def cancel_monitor(self):
        """Cancela as tarefas de monitoramento da rodada ativa."""
        if self._monitor_task is not None and not self._monitor_task.done():
            self._monitor_task.cancel()
        self._monitor_task = None

        if self._pong_task is not None and not self._pong_task.done():
            self._pong_task.cancel()
        self._pong_task = None

    async def _monitor_round(self, round_number):
        """Aguarda conclusão por eventos; só atua em ociosidade ou suspeita de falha."""
        try:
            while round_number == self.node.current_round:
                if self.node.mode == 1:
                    # Modo 1 (sem falhas): na rodada 1 todos enviam seu valor inicial;
                    # em rodadas 2+, se não há novos valores trafegando, encerra por ociosidade.
                    wait_time = (
                        self.node.detection_timeout
                        if round_number == 1
                        else self.node.round_idle_timeout
                    )
                else:
                    wait_time = self.node.detection_timeout

                await asyncio.sleep(wait_time)

                if round_number != self.node.current_round:
                    return

                elapsed_idle = asyncio.get_running_loop().time() - self._last_activity_time
                if elapsed_idle < wait_time * 0.8:
                    continue

                await self.node.event_manager.publish(
                    "ROUND_MONITOR_TIMEOUT",
                    {"round": round_number},
                )
                return
        except asyncio.CancelledError:
            return

    async def on_round_monitor_timeout(self, data):
        """Trata rodadas sem novos valores (Modo 1) ou inicia sonda de falha (Modo 2)."""
        round_number = data["round"]
        if round_number != self.node.current_round:
            return

        expected_peers = self.node.get_correct_peers()
        silent_peers = sorted(expected_peers - self.received_from_round[round_number])

        if not silent_peers:
            await self._try_complete_round(round_number)
            return

        if self.node.mode == 1:
            if round_number >= 2:
                """
                No Modo 1 (Sem falhas) se vizinhos não enviaram mensagem é por que não
                tinham novos valores.
                """
                self.received_from_round[round_number].update(silent_peers)
                await self._try_complete_round(round_number)
            else:
                # Na rodada 1 do Modo 1 todos devem enviar; então o monitoramento deve continuar
                self._start_round_monitor(round_number)
            return

        # Modo 2: se todas as falhas configuradas já foram detectadas e estamos na rodada 2+,
        # os pares restantes estão ativos e apenas sem novos valores para enviar.
        if (
            round_number >= 2
            and len(self.node.failed_processes) >= self.node.configured_failures
        ):
            self.received_from_round[round_number].update(silent_peers)
            await self._try_complete_round(round_number)
            return

        # Consulta apenas os vizinhos silenciosos com PING leve para distinguir
        # ausência de novos valores (ou atraso) de falha real de processo.
        self.pong_received[round_number].clear()
        for peer_id in silent_peers:
            peer_ip = self.node.peers.get(peer_id)
            if not peer_ip:
                continue
            ping = Message(
                sender=self.node.process_id,
                round_number=round_number,
                values=[],
                event_type="PING",
            )
            await self.node.socket_manager.send(ping.serialize(), peer_ip)

        if self._pong_task is not None and not self._pong_task.done():
            self._pong_task.cancel()
        self._pong_task = asyncio.create_task(
            self._await_pong_timeout(round_number, silent_peers)
        )

    async def _await_pong_timeout(self, round_number, silent_peers):
        """Aguarda sem bloquear o EventManager pela resposta das sondas PING."""
        try:
            await asyncio.sleep(self.node.ping_timeout)
            if round_number == self.node.current_round:
                await self.node.event_manager.publish(
                    "PING_TIMEOUT",
                    {"round": round_number, "silent_peers": silent_peers},
                )
        except asyncio.CancelledError:
            return

    async def on_ping_timeout(self, data):
        """Avalia respostas PONG após o prazo e confirma falhas reais de processo."""
        round_number = data["round"]
        silent_peers = data["silent_peers"]
        if round_number != self.node.current_round:
            return

        delayed_alive = False
        for peer_id in silent_peers:
            if peer_id in self.received_from_round[round_number]:
                continue

            if peer_id in self.pong_received[round_number]:
                peer_round_info = self.pong_received[round_number][peer_id]
                peer_round = peer_round_info[0] if peer_round_info else round_number
                if peer_round >= round_number and round_number >= 2:
                    # Vizinho ativo já está nesta rodada ou adiante e sem novos valores.
                    self.received_from_round[round_number].add(peer_id)
                else:
                    # Vizinho ativo ainda está em rodada anterior; aguardar sua mensagem.
                    delayed_alive = True
            else:
                await self.node.event_manager.publish(
                    "NODE_FAILURE",
                    {"process_id": peer_id, "round": round_number},
                )

        completed = await self._try_complete_round(round_number)
        if not completed and delayed_alive:
            self._start_round_monitor(round_number)

    async def _reply_pong(self, ping_message):
        """Responde a uma sonda PING informando a rodada atual do nó."""
        peer_ip = self.node.peers.get(ping_message.sender)
        if not peer_ip:
            return

        pong = Message(
            sender=self.node.process_id,
            round_number=ping_message.round_number,
            values=[self.node.current_round],
            event_type="PONG",
        )
        await self.node.socket_manager.send(pong.serialize(), peer_ip)

    async def on_node_failure(self, data):
        """Remove o nó falho dos pares ativos e verifica se a rodada já pode avançar."""
        failed_id = data["process_id"]
        if self.node.mark_process_failed(failed_id):
            print(
                f"[P{self.node.process_id}] Falha confirmada em P{failed_id} "
                f"(rodada {data.get('round')}). "
                f"Ativos: {sorted(self.node.correct_processes)}, "
                f"Falhos: {sorted(self.node.failed_processes)}"
            )
        await self._try_complete_round(self.node.current_round)
