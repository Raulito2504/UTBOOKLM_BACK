from fastapi import WebSocket, WebSocketDisconnect


class RoomConnectionManager:
    def __init__(self) -> None:
        self.active_connections: dict[str, list[WebSocket]] = {}

    async def connect(self, room_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.register(room_id, websocket)

    def register(self, room_id: str, websocket: WebSocket) -> None:
        """Tracks an already accepted socket."""
        self.active_connections.setdefault(room_id, []).append(websocket)

    def disconnect(self, room_id: str, websocket: WebSocket) -> None:
        connections = self.active_connections.get(room_id, [])
        if websocket in connections:
            connections.remove(websocket)
        if not connections and room_id in self.active_connections:
            del self.active_connections[room_id]

    async def broadcast(self, room_id: str, message: dict) -> None:
        # Iterate a copy: a socket may disconnect while a send is awaited.
        for connection in list(self.active_connections.get(room_id, [])):
            try:
                await connection.send_json(message)
            except (WebSocketDisconnect, RuntimeError):
                # A peer that is closing must not stop delivery to the others;
                # its own handler removes it from the manager.
                continue


manager = RoomConnectionManager()
