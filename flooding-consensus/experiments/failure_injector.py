import random


def validate_experiment_config(mode, total_nodes, total_rounds, fail_count):
    """Valida os parâmetros dos dois modos de operação suportados."""
    if mode not in (1, 2):
        raise ValueError("Modo inválido. Utilize 1 (Sem falhas) ou 2 (Com falhas).")
    if total_nodes < 2:
        raise ValueError("O número de processos participantes deve ser >= 2.")
    if total_rounds < 1:
        raise ValueError("O número total de rodadas deve ser >= 1.")

    if mode == 1:
        if fail_count not in (0, None):
            raise ValueError("No Modo 1 (Sem falhas), não é permitido configurar falhas.")
        return 0

    if fail_count is None or fail_count < 1 or fail_count >= total_nodes:
        raise ValueError(
            "No Modo 2 (Com falhas), a quantidade de falhas deve estar entre 1 e total_nodes - 1."
        )
    return fail_count


class FailureInjector:
    """Seleciona e injeta falhas de processos exclusivamente no Modo 2."""

    def __init__(self, fail_count=0, seed=None):
        self.fail_count = fail_count
        self._rng = random.Random(seed)

    def select_nodes(self, total_nodes):
        """Seleciona aleatoriamente os IDs dos processos que falharão."""
        if self.fail_count <= 0:
            return []
        if self.fail_count >= total_nodes:
            raise ValueError(
                "A quantidade de processos com falha deve ser menor que o total de processos."
            )
        return sorted(self._rng.sample(range(1, total_nodes + 1), self.fail_count))

    def select_failure_schedule(self, total_nodes, total_rounds, fail_round=None):
        """Retorna um dicionário {node_id: rodada_da_falha}."""
        selected = self.select_nodes(total_nodes)
        if not selected:
            return {}

        if fail_round is not None:
            if fail_round < 1 or fail_round > total_rounds:
                raise ValueError(
                    f"fail_round deve estar entre 1 e {total_rounds}."
                )
            return {node_id: fail_round for node_id in selected}

        return {
            node_id: self._rng.randint(1, total_rounds)
            for node_id in selected
        }

    @staticmethod
    def inject_failure(processes_by_id, node_id):
        """Simula falha por parada (crash) encerrando o processo do nó no Mininet."""
        entry = processes_by_id.get(node_id)
        if not entry:
            return False
        process, _ = entry
        if process.poll() is None:
            process.terminate()
            print(f"[FailureInjector] Falha injetada no processo P{node_id}.")
            return True
        return False