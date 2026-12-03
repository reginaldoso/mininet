import asyncio
from collections import defaultdict
import inspect


class EventManager:
    """Barramento de eventos assíncrono (Publish/Subscribe).

    Desacopla produtores e consumidores: componentes publicam eventos na fila
    e handlers inscritos reagem de forma assíncrona sem polling.
    """

    def __init__(self):
        self.queue = asyncio.Queue()
        self._subscribers = defaultdict(list)
        self._running = False
        self._worker_task = None

    def subscribe(self, event_type, handler):
        """Inscreve um callback (síncrono ou assíncrono) para um tipo de evento."""
        if handler not in self._subscribers[event_type]:
            self._subscribers[event_type].append(handler)

    async def publish(self, event_type, data=None):
        """Publica um evento na fila para despacho assíncrono."""
        await self.queue.put({
            "type": event_type,
            "data": data,
        })

    def publish_nowait(self, event_type, data=None):
        """Publica um evento sem aguardar (para contextos síncronos)."""
        self.queue.put_nowait({
            "type": event_type,
            "data": data,
        })

    async def start(self):
        """Inicia a tarefa de despacho contínuo de eventos."""
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._dispatch_loop())

    async def stop(self):
        """Encerra o barramento de forma ordenada após drenar a fila."""
        if not self._running:
            return
        self._running = False
        await self.queue.put(None)
        if self._worker_task is not None:
            await self._worker_task
            self._worker_task = None

    async def _dispatch_loop(self):
        while True:
            event = await self.queue.get()
            try:
                if event is None:
                    break

                event_type = event["type"]
                data = event["data"]

                # Copia a lista para permitir alterações seguras durante o despacho.
                for handler in list(self._subscribers.get(event_type, [])):
                    try:
                        if inspect.iscoroutinefunction(handler):
                            await handler(data)
                        else:
                            result = handler(data)
                            if inspect.isawaitable(result):
                                await result
                    except Exception as error:
                        print(f"[EventManager] Erro no handler de '{event_type}': {error}")
            finally:
                self.queue.task_done()
