import argparse
import asyncio
import json

from consensus.node import Node


def build_parser():
    parser = argparse.ArgumentParser(
        description="Executa um nó do algoritmo Flooding-Based Consensus."
    )
    parser.add_argument("--id", type=int, required=True, help="Identificador do processo.")
    parser.add_argument("--value", type=int, required=True, help="Valor inicial do processo.")
    parser.add_argument("--peers", type=str, required=True, help="JSON {id: ip} dos pares.")
    parser.add_argument("--n", type=int, required=True, help="Número total de processos.")
    parser.add_argument("--rounds", type=int, required=True, help="Número total de rodadas.")
    parser.add_argument(
        "--mode",
        type=int,
        choices=[1, 2],
        default=1,
        help="Modo de operação: 1 (Sem falhas) ou 2 (Com falhas configuráveis).",
    )
    parser.add_argument(
        "--failures",
        type=int,
        default=0,
        help="Quantidade de processos com falha (apenas no Modo 2).",
    )
    parser.add_argument("--port", type=int, default=5000, help="Porta UDP de escuta.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=1.5,
        help="Tempo limite para detecção de falha / ociosidade (segundos).",
    )
    return parser


def validate_args(args):
    if args.n < 2:
        raise ValueError("O número de processos (--n) deve ser pelo menos 2.")
    if args.rounds < 1:
        raise ValueError("O número total de rodadas (--rounds) deve ser pelo menos 1.")
    if args.mode == 1 and args.failures != 0:
        raise ValueError("Modo 1 (Sem falhas) não aceita --failures diferente de 0.")
    if args.mode == 2 and (args.failures < 1 or args.failures >= args.n):
        raise ValueError(
            "No Modo 2, --failures deve ser maior ou igual a 1 e menor que --n."
        )


async def main():
    parser = build_parser()
    args = parser.parse_args()
    validate_args(args)

    raw_peers = json.loads(args.peers)
    peers = {int(process_id): ip for process_id, ip in raw_peers.items()}

    node = Node(
        process_id=args.id,
        initial_value=args.value,
        peers=peers,
        total_nodes=args.n,
        total_rounds=args.rounds,
        mode=args.mode,
        configured_failures=args.failures,
        port=args.port,
        detection_timeout=args.timeout,
    )

    await node.run()


if __name__ == "__main__":
    asyncio.run(main())
