import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# Usa append para não sombrear o pacote oficial 'mininet' pela pasta local 'mininet/'.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from experiments.failure_injector import FailureInjector, validate_experiment_config


def _load_consensus_topology():
    topo_path = Path(__file__).resolve().parent / "topology.py"
    spec = importlib.util.spec_from_file_location("local_consensus_topology", topo_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ConsensusTopology


def build_parser():
    parser = argparse.ArgumentParser(
        description="Orquestrador de experimentos Flooding-Based Consensus no Mininet."
    )
    parser.add_argument(
        "--mode",
        type=int,
        choices=[1, 2],
        help="1 = Modo Sem falhas | 2 = Modo Com falhas configuráveis",
    )
    parser.add_argument(
        "--processes",
        "--n",
        dest="processes",
        type=int,
        help="Número de processos participantes (>= 2).",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        help="Número total de rodadas (>= 1).",
    )
    parser.add_argument(
        "--failures",
        "--fail-count",
        dest="failures",
        type=int,
        default=None,
        help="Quantidade de processos com falha (obrigatório no Modo 2: 1 <= failures < n).",
    )
    parser.add_argument("--port", type=int, default=5000, help="Porta UDP dos processos.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=1.5,
        help="Timeout de detecção de falha (segundos).",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Abre a CLI interativa do Mininet após a execução.",
    )
    return parser


def resolve_configuration(args):
    """Lê configuração via argumentos CLI ou entrada interativa quando omitida."""
    mode = args.mode
    processes = args.processes
    rounds = args.rounds
    failures = args.failures

    if mode is None or processes is None or rounds is None:
        if not sys.stdin.isatty():
            raise ValueError(
                "Informe --mode, --processes (--n) e --rounds (e --failures no Modo 2)."
            )
        print("\n=== Configuração do Flooding Consensus ===")
        print("1 - Modo 1: Sem falhas")
        print("2 - Modo 2: Com falhas configuráveis")
        if mode is None:
            mode = int(input("Escolha o modo (1 ou 2): ").strip())
        if processes is None:
            processes = int(input("Número de processos participantes: ").strip())
        if rounds is None:
            rounds = int(input("Número total de rodadas: ").strip())
        if mode == 2 and failures is None:
            failures = int(
                input(f"Quantidade de processos com falha (1 a {processes - 1}): ").strip()
            )

    if mode == 1 and failures is None:
        failures = 0

    failures = validate_experiment_config(mode, processes, rounds, failures)
    return mode, processes, rounds, failures


def start_experiment(mode, processes_count, rounds, failures, port=5000, timeout=1.5, open_cli=False):
    from mininet.cli import CLI
    from mininet.log import setLogLevel
    from mininet.net import Mininet
    from mininet.node import Controller

    setLogLevel("info")
    os.chdir(PROJECT_ROOT)

    os.makedirs("results/logs", exist_ok=True)
    os.makedirs("results/metrics", exist_ok=True)

    ConsensusTopology = _load_consensus_topology()
    topo = ConsensusTopology(n=processes_count)
    net = Mininet(topo=topo, controller=Controller, autoSetMacs=True)

    processes_by_id = {}
    failing_nodes = []
    if mode == 2:
        injector = FailureInjector(fail_count=failures)
        failing_nodes = injector.select_nodes(processes_count)

    try:
        net.start()
        hosts = net.hosts
        peers = {i: f"10.0.0.{i}" for i in range(1, processes_count + 1)}
        peers_json = json.dumps(peers)

        print("\n===== INICIANDO CONSENSO =====")
        print(f"Modo: {mode} | Processos: {processes_count} | Rodadas: {rounds} | Falhas: {failures}")
        if failing_nodes:
            print(f"Processos selecionados para falha: {failing_nodes}")

        time.sleep(1)

        for i, host in enumerate(hosts, start=1):
            value = i * 10
            command = [
                "python3",
                str(PROJECT_ROOT / "main.py"),
                "--id", str(i),
                "--value", str(value),
                "--peers", peers_json,
                "--n", str(processes_count),
                "--rounds", str(rounds),
                "--mode", str(mode),
                "--failures", str(failures),
                "--port", str(port),
                "--timeout", str(timeout),
            ]
            logfile = open(f"results/logs/process_{i}.log", "w", encoding="utf-8")
            process = host.popen(
                command,
                cwd=str(PROJECT_ROOT),
                stdout=logfile,
                stderr=logfile,
            )
            processes_by_id[i] = (process, logfile)

        if mode == 2 and failing_nodes:
            # Aguarda os processos subirem os sockets e injeta as falhas durante a execução.
            time.sleep(1.0)
            for node_id in failing_nodes:
                FailureInjector.inject_failure(processes_by_id, node_id)

        surviving_ids = [
            pid for pid in processes_by_id if pid not in failing_nodes
        ]
        max_wait = max(10.0, rounds * (timeout + 2.0))
        deadline = time.time() + max_wait

        while time.time() < deadline:
            if all(processes_by_id[pid][0].poll() is not None for pid in surviving_ids):
                break
            time.sleep(0.2)

        print("\n===== RESULTADOS =====")
        for pid in sorted(processes_by_id):
            log_path = PROJECT_ROOT / "results" / "logs" / f"process_{pid}.log"
            status = "FALHA INJETADA" if pid in failing_nodes else "ATIVO"
            print(f"\n--- P{pid} ({status}) ---")
            if log_path.exists():
                print(log_path.read_text(encoding="utf-8").strip())

        if open_cli:
            CLI(net)

    finally:
        print("\nEncerrando processos e rede Mininet...")
        for process, logfile in processes_by_id.values():
            if process.poll() is None:
                process.terminate()
            logfile.close()
        net.stop()


if __name__ == "__main__":
    parser = build_parser()
    parsed_args = parser.parse_args()
    try:
        cfg_mode, cfg_processes, cfg_rounds, cfg_failures = resolve_configuration(parsed_args)
    except ValueError as err:
        parser.error(str(err))

    start_experiment(
        mode=cfg_mode,
        processes_count=cfg_processes,
        rounds=cfg_rounds,
        failures=cfg_failures,
        port=parsed_args.port,
        timeout=parsed_args.timeout,
        open_cli=parsed_args.cli,
    )
