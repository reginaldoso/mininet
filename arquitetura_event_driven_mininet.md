# Arquitetura Orientada a Eventos para Execução do Flooding-Based Consensus com Mininet

## 1. Introdução

Este documento descreve a arquitetura **efetivamente orientada a eventos (Event-Driven Architecture)** implementada no projeto **Flooding-Based Consensus** sobre o emulador de redes **Mininet**.

A arquitetura separa claramente:
- A coordenação do nó e do protocolo de consenso (`Node`);
- O componente **Cliente (Produtor)** (`Client`), responsável por produzir, controlar e disseminar apenas valores inéditos para cada vizinho;
- O componente **Servidor (Consumidor)** (`Server`), responsável por receber datagramas, bufferizar mensagens de rodadas futuras, detectar falhas (no Modo 2) e reagir a eventos;
- O barramento assíncrono de eventos (`EventManager`), que desacopla produtores e consumidores via `asyncio.Queue` (Publish/Subscribe);
- As camadas preservadas de comunicação (`communication/`) e resultados (`results/`).

---

## 2. Organização dos Módulos

```text
flooding-consensus/
│
├── main.py                         # Ponto de entrada individual de cada nó
├── config.json                     # Configuração padrão de referência
├── arquitetura_diagrama.mmd        # Diagrama da arquitetura em Mermaid
│
├── consensus/
│   ├── __init__.py
│   ├── node.py                     # Nó coordenador (estado, rodadas, conjuntos correto/falho)
│   ├── client.py                   # Cliente (Produtor): controle por vizinho e disseminação
│   └── server.py                   # Servidor (Consumidor): recepção, buffer e falhas
│
├── events/
│   ├── __init__.py
│   └── event_manager.py            # Barramento Pub/Sub assíncrono (EventManager)
│
├── communication/                  # MÓDULO PRESERVADO (não modificado)
│   ├── __init__.py
│   ├── message.py                  # Estrutura e serialização JSON de Message
│   └── socket_manager.py           # UDPReceiver e SocketManager (asyncio DatagramProtocol)
│
├── experiments/
│   ├── failure_injector.py         # Validação dos modos e injeção de falhas no Modo 2
│   └── metrics_collector.py        # Coleta de métricas por processo em CSV
│
├── mininet/
│   ├── topology.py                 # Topologia em estrela (ConsensusTopology)
│   └── network_manager.py          # Orquestrador Mininet para os Modos 1 e 2
│
└── results/                        # PASTA PRESERVADA (não modificada em sua estrutura)
    ├── logs/
    └── metrics/
```

---

## 3. Componentes da Arquitetura

### 3.1. Node (`consensus/node.py`)

Representa um processo distribuído $P_i$ executando o consenso e mantém o estado compartilhado essencial:
- `process_id`: identificador único do processo.
- `values` ($V$): conjunto de valores conhecidos localmente (inicia com $\{v_i\}$).
- `peers`: dicionário `{peer_id: ip}` dos vizinhos atualmente ativos.
- `correct_processes` e `failed_processes`: conjuntos explícitos que separam os processos considerados corretos dos processos confirmadamente falhos.
- `total_nodes`: contador de processos ativos (decrementado quando uma falha é confirmada).
- `current_round` e `total_rounds`: controle da rodada atual até o total de rodadas configurado pelo usuário.
- `mode` (`1` ou `2`) e `configured_failures`: modo de operação e limite de falhas configuradas.

O `Node` conecta `EventManager`, `SocketManager`, `MetricsCollector`, `Client` e `Server` (exposto também como `self.message_handler` para manter compatibilidade integral com o módulo preservado `communication/socket_manager.py`), reagindo aos eventos `NODE_STARTED` e `ROUND_COMPLETED` e calculando a decisão final $d_i = \min(V)$ ao término da última rodada.

### 3.2. Cliente / Produtor (`consensus/client.py`)

Responsável pela produção, controle individualizado por vizinho e disseminação dos valores:
- Inscreve-se no evento `ROUND_STARTED`.
- Mantém `sent_to_neighbor[peer_id]`, um conjunto individualizado para cada vizinho contendo os valores já enviados a ele ou recebidos diretamente dele (`mark_known_by_neighbor`).
- Ao iniciar cada rodada, calcula para cada vizinho ativo:
  $$\text{unsent}(P_j) = V \setminus \text{sent\_to\_neighbor}[P_j]$$
- Só transmite uma mensagem `CONSENSUS_UPDATE` quando `unsent(Pj)` não é vazio, evitando retransmissões redundantes.
- Atualiza `sent_to_neighbor[peer_id]` após cada envio e publica `MESSAGE_SENT` e `ROUND_DISSEMINATED`.

### 3.3. Servidor / Consumidor (`consensus/server.py`)

Responsável pelo consumo de mensagens da rede e pelo tratamento reativo de eventos:
- Recebe pacotes via `handle(data)` (chamado por `UDPReceiver.datagram_received` em `communication/socket_manager.py`), contabiliza o recebimento em `MetricsCollector` e publica `PACKET_RECEIVED`.
- **Bufferização por rodada (`pending_messages[round]`):** mensagens recebidas de rodadas futuras (`message.round_number > node.current_round`) ou antes da disseminação local da rodada são armazenadas no buffer indexado por rodada e processadas assim que o nó entra naquela rodada (`ROUND_DISSEMINATED`). Isso elimina o descarte de mensagens causado por micro-dessincronização do escalonador do sistema operacional.
- Atualiza `node.values` ao receber valores novos (publicando `VALUE_RECEIVED`), registra no `Client` que o remetente já conhece os valores enviados e publica `MESSAGE_RECEIVED`.
- Verifica imediatamente após cada mensagem se todos os pares em `correct_processes` concluíram a rodada atual; quando positivo, publica `ROUND_COMPLETED` sem necessidade de *polling*.
- **Monitoramento e Detecção de Falhas:** um monitor não-bloqueante atua apenas quando a rodada fica ociosa ou quando há suspeita de falha no Modo 2. No Modo 2, envia sondas `PING` exclusivamente aos vizinhos silenciosos; caso não respondam `PONG` dentro de `ping_timeout`, confirma a falha publicando `NODE_FAILURE`, remove o processo falho de `peers` e `correct_processes`, move-o para `failed_processes` e decrementa `total_nodes`.

### 3.4. Barramento de Eventos (`events/event_manager.py`)

Implementa um barramento Publish/Subscribe real baseado em `asyncio.Queue`:
- `subscribe(event_type, handler)`: registra callbacks síncronos ou assíncronos por tipo de evento.
- `publish(event_type, data)`: enfileira eventos sem bloquear o produtor.
- `_dispatch_loop()`: tarefa assíncrona dedicada que consome eventos em ordem FIFO e aciona todos os handlers inscritos.

**Eventos do sistema:**

| Evento | Emissor | Consumidor(es) | Finalidade |
| :--- | :--- | :--- | :--- |
| `NODE_STARTED` | `Node` | `Node` | Inicia a primeira rodada (`ROUND_STARTED`). |
| `ROUND_STARTED` | `Node` | `Client` | Dispara a disseminação seletiva por vizinho. |
| `MESSAGE_SENT` | `Client` | Observadores | Registra envio efetivo de valores inéditos a um vizinho. |
| `ROUND_DISSEMINATED` | `Client` | `Server` | Drena buffer da rodada e verifica conclusão. |
| `PACKET_RECEIVED` | `Server.handle` | `Server` | Processa ou bufferiza o datagrama recebido. |
| `VALUE_RECEIVED` | `Server` | Observadores | Sinaliza aprendizado de valores inéditos. |
| `MESSAGE_RECEIVED` | `Server` | Observadores | Registra processamento de mensagem de consenso. |
| `ROUND_MONITOR_TIMEOUT` | Monitor (`Server`) | `Server` | Trata ociosidade (rodada 2+) ou dispara `PING` (Modo 2). |
| `PING_TIMEOUT` | Timer (`Server`) | `Server` | Avalia respostas `PONG` e confirma falhas reais. |
| `NODE_FAILURE` | `Server` | `Server` / `Node` | Remove o nó falho de `peers` e decrementa `total_nodes`. |
| `ROUND_COMPLETED` | `Server` | `Node` | Avança para a próxima rodada ou finaliza o consenso. |
| `CONSENSUS_REACHED` | `Node` | Observadores | Sinaliza a decisão final $\min(V)$. |

---

## 4. Fluxo de Produção, Recebimento, Disseminação e Controle por Vizinho

1. **Produção inicial:** ao receber `NODE_STARTED`, o `Node` inicia a rodada `1` com $V = \{v_i\}$.
2. **Disseminação controlada (`Client`):**
   - Para cada vizinho $P_j \in \text{peers}$, o `Client` calcula `V - sent_to_neighbor[Pj]`.
   - Na rodada `1`, todos os vizinhos recebem $\{v_i\}$.
   - Ao receber $\{v_j\}$ de $P_j$, o `Server` informa ao `Client` que $P_j$ já possui $\{v_j\}$ (`sent_to_neighbor[Pj].add(v_j)`).
   - Na rodada `2`, $P_i$ envia a $P_j$ somente os valores aprendidos de outros nós que ainda não foram enviados a $P_j$.
   - Se o mesmo valor chegar novamente por outro caminho, ou se em rodadas posteriores (`3+`) todos os vizinhos ativos já tiverem todos os valores conhecidos, **nenhuma retransmissão é enviada** para quem já recebeu o valor.
3. **Recebimento e avanço reativo (`Server`):**
   - Mensagens da rodada atual ou anteriores são processadas imediatamente; mensagens de rodadas futuras ficam em `pending_messages[r]`.
   - Assim que todos os vizinhos em `correct_processes` tiverem contribuído na rodada $r$ (ou confirmarem ausência de novos valores), o evento `ROUND_COMPLETED` dispara o avanço de rodada sem *busy-wait* ou *polling*.

---

## 5. Modos de Operação e Execução

O sistema opera **exclusivamente** com dois modos de operação:

### Modo 1 — Sem falhas
- **Parâmetros obrigatórios:** número de processos participantes (`--processes` / `--n`) e número total de rodadas (`--rounds`).
- **Comportamento:** todos os processos permanecem ativos durante toda a simulação, sem injeção de falhas. A duração de cada rodada com tráfego depende exclusivamente do recebimento das mensagens dos processos corretos (e em rodadas sem novos valores para enviar, um curto intervalo de ociosidade encerra a rodada sem retransmitir dados).

**Exemplo de execução (Mininet):**
```bash
sudo python3 flooding-consensus/mininet/network_manager.py --mode 1 --processes 5 --rounds 3
```

**Exemplo de execução individual de nó (`main.py`):**
```bash
python3 flooding-consensus/main.py --id 1 --value 10 --peers '{"1":"10.0.0.1","2":"10.0.0.2","3":"10.0.0.3"}' --n 3 --rounds 2 --mode 1
```

### Modo 2 — Com falhas configuráveis
- **Parâmetros obrigatórios:** número de processos participantes (`--processes` / `--n`), número total de rodadas (`--rounds`) e quantidade de processos com falha (`--failures`, devendo satisfazer $1 \le \text{failures} < \text{processes}$).
- **Comportamento:** o `FailureInjector` seleciona a quantidade configurada de processos e encerra suas execuções durante o experimento. Os nós sobreviventes detectam a ausência de resposta via `PING`/`PONG` após o `detection_timeout`, disparam `NODE_FAILURE`, removem o processo falho de `peers` e `correct_processes`, decrementam `total_nodes` e continuam as rodadas até concluir o consenso.
- *(Nota teórica: no algoritmo Flooding-Based Consensus, recomenda-se configurar `rounds >= failures + 1` para garantir convergência caso ocorram falhas durante a propagação).*

**Exemplo de execução (Mininet):**
```bash
sudo python3 flooding-consensus/mininet/network_manager.py --mode 2 --processes 5 --rounds 3 --failures 1
```

**Exemplo de execução individual de nó (`main.py`):**
```bash
python3 flooding-consensus/main.py --id 1 --value 10 --peers '{"1":"10.0.0.1","2":"10.0.0.2","3":"10.0.0.3"}' --n 3 --rounds 3 --mode 2 --failures 1
```

*(Caso `network_manager.py` seja executado em terminal interativo sem argumentos, o sistema solicita modo, número de processos, rodadas e — no Modo 2 — a quantidade de falhas pela entrada padrão.)*

---

## 6. Rodadas, Tratamento de Falhas e Alinhamento com as Observações

A refatoração atende integralmente às observações levantadas durante o desenvolvimento:
1. **Sem timeout fixo de 5s abortando rodadas:** o antigo `round_timeout = 5` que interrompia nós com erro (`Timeout na rodada 2`) foi substituído por sincronização baseada em eventos. A rodada dura o tempo necessário para receber os valores dos processos corretos; em rodadas sem novos valores (devido à supressão de retransmissões redundantes), utiliza-se apenas um encerramento por ociosidade (Modo 1) ou confirmação de atividade via `PING`/`PONG` (Modo 2).
2. **Separação explícita entre corretos e falhos:** `Node` mantém `correct_processes`, `failed_processes`, `peers` e `total_nodes`, atualizados atomicamente em `mark_process_failed()` quando `NODE_FAILURE` é confirmado.
3. **Bufferização de rodadas futuras:** o descarte de mensagens `message.round_number > node.current_round` foi substituído por `pending_messages[round_number]`, eliminando deadlocks por micro-dessincronização entre processos.

---

## 7. Diagrama da Arquitetura Atualizada

O diagrama abaixo representa a estrutura final do nó orientado a eventos, a interação entre **Cliente (Produtor)** e **Servidor (Consumidor)** via `EventManager`, o controle individualizado `sent_to_neighbor`, a comunicação UDP entre nós e a integração com os módulos preservados `communication/` e `results/`.

- **Arquivo do diagrama:** [arquitetura_diagrama.mmd](flooding-consensus/arquitetura_diagrama.mmd)

```mermaid
flowchart TB
    subgraph NODE["Nó de Consenso — consensus/node.py (Node)"]
        STATE["Estado do Nó (values, current_round, total_rounds, correct_processes, failed_processes, peers, total_nodes)"]
        EM["Barramento de Eventos — events/event_manager.py (EventManager Pub/Sub)"]

        subgraph PROD["Cliente / Produtor — consensus/client.py (Client)"]
            CTRL["Controle por Vizinho (sent_to_neighbor por peer_id)"]
            DISS["Disseminação Seletiva (envia apenas valores inéditos ao vizinho)"]
            CTRL --> DISS
        end

        subgraph CONS["Servidor / Consumidor — consensus/server.py (Server)"]
            RECV["Recebimento e Buffer por Rodada (pending_messages e received_from_round)"]
            PROC["Atualização de Valores e Detecção de Falhas (Modo 2: PING/PONG -> NODE_FAILURE)"]
            SYNC["Sincronização Reativa de Rodadas (ROUND_COMPLETED)"]
            RECV --> PROC
            PROC --> SYNC
        end
    end

    subgraph COMM["Camada Preservada — communication/ (NÃO MODIFICADA)"]
        SM["SocketManager e UDPReceiver (communication/socket_manager.py)"]
        MSG["Message (communication/message.py)"]
    end

    subgraph RES["Camada de Métricas e Resultados — experiments/ e results/ (NÃO MODIFICADA)"]
        MC["MetricsCollector (experiments/metrics_collector.py)"]
        OUT["results/metrics/*.csv e results/logs/*.log (PRESERVADOS)"]
        MC --> OUT
    end

    PEERS["Demais Nós na Rede Mininet (Hosts h1..hn via UDP)"]

    STATE <--> PROD
    STATE <--> CONS

    EM -- "ROUND_STARTED" --> DISS
    DISS -- "MESSAGE_SENT / ROUND_DISSEMINATED" --> EM
    DISS -- "Message (CONSENSUS_UPDATE)" --> MSG
    MSG --> SM
    SM -- "Datagramas UDP (apenas valores novos)" --> PEERS
    SM -- "register_sent()" --> MC

    PEERS -- "Datagramas UDP (CONSENSUS_UPDATE / PING / PONG)" --> SM
    SM -- "handle(data)" --> RECV
    RECV -- "register_received()" --> MC
    RECV -- "PACKET_RECEIVED" --> EM
    EM -- "PACKET_RECEIVED / ROUND_DISSEMINATED / ROUND_MONITOR_TIMEOUT / PING_TIMEOUT / NODE_FAILURE" --> CONS
    PROC -- "mark_known_by_neighbor()" --> CTRL
    PROC -- "VALUE_RECEIVED / MESSAGE_RECEIVED / NODE_FAILURE" --> EM
    SYNC -- "ROUND_COMPLETED" --> EM
    EM -- "ROUND_COMPLETED / NODE_STARTED / CONSENSUS_REACHED" --> STATE
    STATE -- "save(decision, rounds, success)" --> MC
```
