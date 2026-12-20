"""socks2http.py — 把 SOCKS5 代理转换为本机 HTTP 代理。

socks5h 语义: 域名不在本地解析, 原样交给 SOCKS5 服务端解析 (ATYP=DOMAINNAME),
等价于 curl 中的 socks5h://。

用法:
    python3 socks2http.py --socks 127.0.0.1:1080
    python3 socks2http.py --socks user:pass@10.0.0.1:1080 --listen 0.0.0.0 --port 8118

验证:
    curl -x http://127.0.0.1:8118 https://example.com   # HTTPS 走 CONNECT 隧道
    curl -x http://127.0.0.1:8118 http://example.com/   # HTTP 走绝对 URI 转发

仅依赖 Python 标准库。
"""

import argparse
import base64
import ipaddress
import re
import select
import socket
import sys
import threading
from urllib.parse import urlsplit

BUFSIZE = 65536
MAX_HEAD = 65536

# 逐跳头, 不转发给上游
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "upgrade",
}

SOCKS_ERR = {
    1: "general SOCKS server failure",
    2: "connection not allowed by ruleset",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


class ProxyError(Exception):
    """可转为 HTTP 502 返回给客户端的错误。"""


def close_quietly(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProxyError("连接在对握手中被对端关闭")
        buf += chunk
    return bytes(buf)


def readline(sock):
    buf = bytearray()
    while not buf.endswith(b"\n"):
        c = sock.recv(1)
        if not c:
            raise ProxyError("连接在读行时被对端关闭")
        buf += c
        if len(buf) > MAX_HEAD:
            raise ProxyError("行过长")
    return bytes(buf)


def relay(a, b):
    """双向转发, 任一端 EOF 或出错即结束。"""
    try:
        while True:
            r, _, _ = select.select([a, b], [], [])
            for s in r:
                data = s.recv(BUFSIZE)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        pass


def socks5_connect(cfg, dst_host, dst_port):
    """与 SOCKS5 上游握手并请求 dst_host:dst_port, 返回已连接的 socket。"""
    sock = socket.create_connection(
        (cfg.socks_host, cfg.socks_port), timeout=cfg.timeout
    )
    try:
        if cfg.socks_user is not None:
            sock.sendall(b"\x05\x01\x02")  # 请求 用户名/密码 认证
        else:
            sock.sendall(b"\x05\x01\x00")  # 请求 无认证
        ver, method = recv_exact(sock, 2)
        if ver != 0x05:
            raise ProxyError("上游不是 SOCKS5 服务")
        if method == 0xFF:
            raise ProxyError("上游不接受我方提供的认证方式")
        if method == 0x02:
            if cfg.socks_user is None:
                raise ProxyError(
                    "上游要求用户名/密码认证, 请用 --socks user:pass@host:port"
                )
            u = cfg.socks_user.encode()
            p = (cfg.socks_pass or "").encode()
            sock.sendall(bytes([0x01, len(u)]) + u + bytes([len(p)]) + p)
            if recv_exact(sock, 2)[1] != 0x00:
                raise ProxyError("SOCKS5 用户名/密码认证失败")
        elif method != 0x00:
            raise ProxyError(f"不支持的认证方式: {method}")

        # 目标地址: IP 用原始字节; 域名用 ATYP=3 原样上送 => socks5h
        try:
            ip = ipaddress.ip_address(dst_host)
            atyp, addr = (0x01, ip.packed) if ip.version == 4 else (0x04, ip.packed)
        except ValueError:
            try:
                addr = dst_host.encode("ascii")
            except UnicodeEncodeError:
                addr = dst_host.encode("idna")
            atyp = 0x03
            if not 1 <= len(addr) <= 255:
                raise ProxyError("目标域名非法")
        addr_field = bytes([len(addr)]) + addr if atyp == 0x03 else addr

        sock.sendall(
            b"\x05\x01\x00" + bytes([atyp]) + addr_field + dst_port.to_bytes(2, "big")
        )
        rep = recv_exact(sock, 4)
        if rep[1] != 0x00:
            raise ProxyError(f"SOCKS5 连接失败: {SOCKS_ERR.get(rep[1], rep[1])}")
        atyp = rep[3]
        if atyp == 0x01:
            recv_exact(sock, 4 + 2)
        elif atyp == 0x03:
            recv_exact(sock, recv_exact(sock, 1)[0] + 2)
        elif atyp == 0x04:
            recv_exact(sock, 16 + 2)
        else:
            raise ProxyError(f"未知地址类型: {atyp}")
    except Exception:
        close_quietly(sock)
        raise
    sock.settimeout(None)
    return sock


def recv_head(sock):
    """读取请求头, 返回 (头, 头之后的剩余字节)。剩余字节可能是提前到达的请求体/隧道数据。"""
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(BUFSIZE)
        if not chunk:
            break
        buf += chunk
        if len(buf) > MAX_HEAD:
            raise ProxyError("请求头过大")
    head, _, rest = bytes(buf).partition(b"\r\n\r\n")
    return head + b"\r\n\r\n", rest


class Prefetched:
    """先回放 recv_head 多读到的字节, 再继续从底层 socket 读。"""

    def __init__(self, sock, prefetched):
        self.sock = sock
        self.buf = prefetched

    def recv(self, n):
        if self.buf:
            data, self.buf = self.buf[:n], self.buf[n:]
            return data
        return self.sock.recv(n)


def split_hostport(target, default_port=443):
    host, sep, port_s = target.rpartition(":")
    if not sep:
        host, port_s = target, None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    port = default_port
    if port_s:
        try:
            port = int(port_s)
        except ValueError:
            raise ProxyError(f"非法目标地址: {target}")
    if not host:
        raise ProxyError(f"非法目标地址: {target}")
    return host, port


def reply_error(client, status, msg):
    try:
        body = msg.encode("utf-8", "replace")
        client.sendall(
            b"HTTP/1.1 "
            + status.encode()
            + b"\r\nContent-Type: text/plain; charset=utf-8\r\n"
            + b"Content-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
    except OSError:
        pass


def do_tunnel(client, target, cfg, rest):
    """处理 CONNECT: 建立到目标的 SOCKS5 连接后双向透传。"""
    host, port = split_hostport(target)
    upstream = socks5_connect(cfg, host, port)
    try:
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if rest:
            upstream.sendall(rest)  # 客户端随 CONNECT 提前发出的数据
        client.settimeout(None)
        relay(client, upstream)
    except OSError:
        pass
    finally:
        close_quietly(upstream)


def forward_exact(src, dst, n):
    while n > 0:
        data = src.recv(min(BUFSIZE, n))
        if not data:
            raise ProxyError("客户端在发送请求体时关闭连接")
        dst.sendall(data)
        n -= len(data)


def forward_chunked(src, dst):
    """逐块读取客户端 chunked 请求体并转发, 直到终止块。"""
    while True:
        line = readline(src).strip()
        try:
            size = int(line.split(b";", 1)[0].strip(), 16)
        except ValueError:
            raise ProxyError("非法 chunked 编码")
        if size == 0:
            while True:  # 转发 trailer 直到空行
                line = readline(src)
                dst.sendall(line)
                if line in (b"\r\n", b"\n", b""):
                    break
            break
        dst.sendall(f"{size:x}\r\n".encode())
        forward_exact(src, dst, size)
        dst.sendall(readline(src))  # 块尾 CRLF
    dst.sendall(b"0\r\n\r\n")


def do_forward(client, method, target, header_lines, cfg, rest):
    """处理普通 HTTP 请求: 解析绝对 URI, 经 SOCKS5 转发到目标。"""
    parts = urlsplit(target)
    if parts.scheme != "http":
        raise ProxyError(f"不支持的协议: {parts.scheme or target}")
    host = parts.hostname
    if not host:
        raise ProxyError("请求缺少主机, 需要绝对 URL (http://...)")
    port = parts.port or 80
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query

    pairs = []
    for line in header_lines:
        name, sep, value = line.partition(":")
        if sep:
            pairs.append((name.strip(), value.strip()))
    conn_tokens = set()
    for n, v in pairs:
        if n.lower() == "connection":
            conn_tokens.update(t.strip().lower() for t in v.split(",") if t.strip())

    out = [f"{method} {path} HTTP/1.1"]
    has_host = False
    clen = None
    chunked = False
    for n, v in pairs:
        ln = n.lower()
        if ln in HOP_HEADERS or ln in conn_tokens:
            continue
        if ln == "content-length":
            try:
                clen = int(v)
            except ValueError:
                raise ProxyError("非法 Content-Length")
            continue
        if ln == "transfer-encoding":
            if "chunked" in v.lower():
                chunked = True
            continue
        if ln == "host":
            has_host = True
        out.append(f"{n}: {v}")
    if not has_host:
        out.append(f"Host: {host}" + (f":{port}" if port != 80 else ""))
    if parts.username:
        cred = f"{parts.username}:{parts.password or ''}"
        out.append("Authorization: Basic " + base64.b64encode(cred.encode()).decode())
    if chunked:
        out.append("Transfer-Encoding: chunked")
    elif clen is not None:
        out.append(f"Content-Length: {clen}")
    out.append("Connection: close")  # 让上游响应后关闭, 便于收尾

    head = ("\r\n".join(out) + "\r\n\r\n").encode("latin-1", "replace")
    upstream = socks5_connect(cfg, host, port)
    try:
        upstream.sendall(head)
        src = Prefetched(client, rest)  # 回放可能已读入的请求体前缀
        if chunked:
            forward_chunked(src, upstream)
        elif clen:
            forward_exact(src, upstream, clen)
        client.settimeout(None)
        relay(client, upstream)  # 上游响应透传给客户端, 直到关闭
    finally:
        close_quietly(upstream)


def handle_client(client, cfg):
    try:
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        client.settimeout(cfg.timeout)
        head, rest = recv_head(client)
        if not head:
            return
        lines = head.split(b"\r\n")
        try:
            request_line = lines[0].decode("latin-1")
            method, target, _version = request_line.split(" ", 2)
        except ValueError:
            raise ProxyError("非法请求行")
        header_lines = [l.decode("latin-1") for l in lines[1:] if l]
        if method.upper() == "CONNECT":
            do_tunnel(client, target, cfg, rest)
        else:
            do_forward(client, method, target, header_lines, cfg, rest)
    except ProxyError as e:
        reply_error(client, "502 Bad Gateway", str(e))
    except (OSError, ValueError) as e:
        reply_error(client, "502 Bad Gateway", str(e))
    finally:
        close_quietly(client)


def build_server(cfg):
    family = socket.AF_INET
    try:
        if ipaddress.ip_address(cfg.listen).version == 6:
            family = socket.AF_INET6
    except ValueError:
        pass
    srv = socket.socket(family, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((cfg.listen, cfg.port))
    srv.listen(128)
    return srv


def accept_loop(srv, cfg):
    while True:
        client, _addr = srv.accept()
        threading.Thread(target=handle_client, args=(client, cfg), daemon=True).start()


def serve(cfg):
    srv = build_server(cfg)
    host, port = srv.getsockname()[:2]
    auth = f"{cfg.socks_user}@" if cfg.socks_user else ""
    print(
        f"[*] HTTP 代理监听: http://{host}:{port}  ->  socks5://{auth}{cfg.socks_host}:{cfg.socks_port}"
    )
    print("[*] Ctrl+C 退出")
    accept_loop(srv, cfg)


def parse_socks_spec(spec):
    spec = re.sub(r"^socks5h?://", "", spec.strip(), flags=re.I)
    userinfo, at, hostport = spec.rpartition("@")
    host, _, port_s = hostport.rpartition(":")
    user = pwd = None
    if at:
        user, _, pwd = userinfo.partition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_s)
        assert 0 < port < 65536 and host
    except (ValueError, AssertionError):
        raise argparse.ArgumentTypeError(
            f"--socks 格式应为 [user:pass@]host:port, 收到: {spec}"
        )
    return host, port, user, pwd


def main():
    ap = argparse.ArgumentParser(
        description="把 SOCKS5 (socks5h) 代理转换为本机 HTTP 代理",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n  python3 socks2http.py --socks user:pass@1.2.3.4:1080 --port 8118\n"
        "  curl -x http://127.0.0.1:8118 https://example.com",
    )
    ap.add_argument(
        "--socks",
        required=True,
        type=parse_socks_spec,
        metavar="[user:pass@]HOST:PORT",
        help="上游 SOCKS5 代理地址",
    )
    ap.add_argument(
        "--listen", default="127.0.0.1", help="HTTP 代理监听地址 (默认 127.0.0.1)"
    )
    ap.add_argument(
        "--port", type=int, default=8118, help="HTTP 代理监听端口 (默认 8118)"
    )
    ap.add_argument(
        "--timeout", type=int, default=10, help="握手/读头超时秒数 (默认 10)"
    )
    args = ap.parse_args()
    args.socks_host, args.socks_port, args.socks_user, args.socks_pass = args.socks
    try:
        serve(args)
    except KeyboardInterrupt:
        print("\n[*] 已退出", file=sys.stderr)
    except OSError as e:
        print(f"[!] {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
