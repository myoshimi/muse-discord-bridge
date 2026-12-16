export default {
  fetch(request) {
    if (
      request.headers.get("Upgrade") !== "websocket" ||
      request.headers.get("Authorization") !== "Bearer local-test"
    ) {
      return new Response(null, { status: 400 });
    }
    const [client, server] = Object.values(new WebSocketPair());
    server.accept();
    server.addEventListener("message", ({ data }) => server.send(data));
    return new Response(null, { status: 101, webSocket: client });
  },
};
