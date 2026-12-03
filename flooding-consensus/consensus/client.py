from collections import defaultdict

from communication.message import Message


class Client:
    """Componente Cliente (Produtor) do consenso.

    Responsável pela produção, controle individualizado por vizinho e
    disseminação apenas dos valores ainda não enviados a cada destinatário.
    """

    def __init__(self, node):
        self.node = node
        # Mapeia neighbor_id -> conjunto de valores já enviados/conhecidos por esse vizinho.
        self.sent_to_neighbor = defaultdict(set)
        self.node.event_manager.subscribe("ROUND_STARTED", self.on_round_started)

    def mark_known_by_neighbor(self, neighbor_id, values):
        """Registra valores que o vizinho já possui (ex.: recebidos diretamente dele)."""
        if neighbor_id != self.node.process_id:
            self.sent_to_neighbor[neighbor_id].update(values)

    def get_unsent_values(self, neighbor_id):
        """Retorna os valores locais ainda não enviados ao vizinho informado."""
        return sorted(self.node.values - self.sent_to_neighbor[neighbor_id])

    async def on_round_started(self, data):
        """Reage ao início da rodada disseminando apenas valores inéditos por vizinho."""
        round_number = data["round"]
        await self.disseminate(round_number)
        await self.node.event_manager.publish(
            "ROUND_DISSEMINATED",
            {"round": round_number},
        )

    async def disseminate(self, round_number):
        """Envia para cada vizinho ativo apenas os valores que ele ainda não recebeu."""
        for peer_id, peer_ip in list(self.node.peers.items()):
            if peer_id == self.node.process_id or peer_id not in self.node.correct_processes:
                continue

            unsent_values = self.get_unsent_values(peer_id)
            if not unsent_values:
                continue

            message = Message(
                sender=self.node.process_id,
                round_number=round_number,
                values=unsent_values,
                event_type="CONSENSUS_UPDATE",
            )

            await self.node.socket_manager.send(
                message.serialize(),
                peer_ip,
            )

            self.sent_to_neighbor[peer_id].update(unsent_values)

            await self.node.event_manager.publish(
                "MESSAGE_SENT",
                {
                    "round": round_number,
                    "recipient": peer_id,
                    "values": unsent_values,
                },
            )
