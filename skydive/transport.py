"""One bounded idle HTTPS connection for sequential model requests."""
import http.client
import io
import select
import threading
import time
import urllib.error
import urllib.request
import urllib.response


BODY_LIMIT = 1024 * 1024


class IdleHTTPS:
    """Check out exclusively. A stopped task may still be reading its own reply."""
    def __init__(self, lifetime=30):
        self.lifetime = lifetime
        self.lock = threading.Lock()
        self.slot = None

    def take(self, key):
        with self.lock:
            if not self.slot or self.slot[0] != key:
                return None
            _, conn, timer = self.slot
            self.slot = None
            timer.cancel()
        try:
            # Do not send another POST on a connection with EOF or unread input.
            if conn.sock and not conn.sock.pending() and not select.select([conn.sock], [], [], 0)[0]:
                return conn
        except (OSError, ValueError):
            pass
        conn.close()
        return None

    def put(self, key, conn):
        timer = threading.Timer(self.lifetime, self._expire, (conn,))
        timer.daemon = True
        with self.lock:
            old = self.slot
            self.slot = (key, conn, timer)
            timer.start()
        if old:
            old[2].cancel()
            old[1].close()

    def _expire(self, conn):
        with self.lock:
            if not self.slot or self.slot[1] is not conn:
                return
            self.slot = None
        conn.close()


_idle = IdleHTTPS()


class ModelHTTPSHandler(urllib.request.HTTPSHandler):
    """Keep urllib's proxy selection, certificate checks and HTTP error processing."""
    def https_open(self, req):
        if req.has_header("Proxy-authorization") or req.get_method() != "POST":
            return super().https_open(req)
        # Partition by exact destination, proxy route, timeout and account.
        # Only an ephemeral comparison value survives, never the bearer header.
        key = (req.full_url, req.host, req.timeout, hash(req.get_header("Authorization")))
        start = time.monotonic()
        conn = _idle.take(key)
        reused = conn is not None
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(req.host, timeout=req.timeout, context=self._context)
                if req._tunnel_host:
                    conn.set_tunnel(req._tunnel_host)
                conn.connect()
            connected = time.monotonic()
            conn.request("POST", req.selector, req.data, dict(req.header_items()))
            with conn.getresponse() as reply:
                headers = time.monotonic()
                if not 200 <= reply.status < 300:
                    raise urllib.error.HTTPError(req.full_url, reply.status, reply.reason, reply.headers, None)
                consume = getattr(req, "consume_sse", None)
                streamed = bool(consume and reply.headers.get_content_type() == "text/event-stream")
                if streamed:
                    # Consume while the socket is live, before buffering the full HTTP body.
                    text = consume(reply)
                    if reply.length is not None or reply.chunked:
                        tail = reply.read(4097)
                        if len(tail) > 4096 or tail.strip():
                            raise http.client.HTTPException("unexpected data after stream")
                    body = b""
                else:
                    body = reply.read(BODY_LIMIT + 1)
                if len(body) <= BODY_LIMIT and reply.length:
                    raise http.client.IncompleteRead(body, reply.length)
                response = urllib.response.addinfourl(io.BytesIO(body), reply.headers, req.full_url, reply.status)
                response.msg = reply.reason
                if streamed:
                    response.stream_text = text
                mode = "复用连接" if reused else f"建连 {round((connected-start)*1000)} ms"
                response.phase_times = (f"{mode} · 请求到响应头 {round((headers-connected)*1000)} ms"
                                        f" · 接收正文 {round((time.monotonic()-headers)*1000)} ms")
                if (not reply.will_close and reply.isclosed() and conn.sock
                        and len(body) <= BODY_LIMIT and reply.status == 200):
                    _idle.put(key, conn)
                    conn = None
                return response
        except urllib.error.HTTPError:
            raise
        except (http.client.HTTPException, OSError) as exc:
            # A request may already have been billed. Never replay it silently.
            raise urllib.error.URLError("HTTPS 连接失败或响应不完整") from exc
        finally:
            if conn is not None:
                conn.close()
