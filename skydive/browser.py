"""One opt-in, ephemeral Edge window. The model never supplies JS or selectors."""
import ctypes
import queue
import threading
import time
import uuid

from .desktop import foreground

# Retain element identity in a Playwright JSHandle, not a page global.
SCAN = """() => {
 const describe = e => {
   if (!document.hasFocus() || document.hidden || !e.isConnected ||
       e.matches(':disabled,[aria-disabled=true]') || e.closest('[inert]')) return null;
   const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
   if (r.width<6 || r.height<6 || !e.contains(document.elementFromPoint(x,y))) return null;
   const style=getComputedStyle(e);
   if (style.visibility!=='visible' || Number(style.opacity)===0) return null;
   const name=(e.innerText || e.getAttribute('aria-label') || '').trim();
   if (!name || name.length>80) return null;
   return {name, role:e.tagName, x, y, url:location.href, href:e.getAttribute('href')};
 };
 const rows=[];
 if (/^https?:$/.test(location.protocol)) {
   for (const e of Array.from(document.querySelectorAll('button,a[href],[role=button]')).slice(0,800)) {
     const data=describe(e);
     if (data) rows.push({e,data});
     if (rows.length===48) break;
   }
 }
 return {rows,describe};
}"""
LIST = "s=>s.rows.map(({data:{name,role}})=>({name,role}))"
CLICK = """(s, arg) => {
 const row=s.rows[arg.index];
 if (!row || Date.now()>arg.expires ||
     JSON.stringify(s.describe(row.e))!==JSON.stringify(row.data)) return false;
 row.e.click();
 return true;
}"""


class Browser:
    def __init__(self, notify):
        self.owner = None
        self.notify = notify
        self.jobs = queue.Queue()
        self.thread = None

    def open(self):
        if self.thread and self.thread.is_alive():
            self.notify("请使用已打开的专用 Edge 窗口。")
            return
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        self.jobs.put(None)

    def _run(self):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=False,
                                            chromium_sandbox=True, timeout=12000)
                page = browser.new_page(no_viewport=True)
                tag = "WinSkydive-" + uuid.uuid4().hex
                page.set_content("<title>"+tag+"</title><h2>请在地址栏打开目标网页</h2>")
                page.bring_to_front()
                for _ in range(40):
                    hwnd, pid = foreground()
                    buf = ctypes.create_unicode_buffer(512)
                    ctypes.windll.user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 512)
                    if tag in buf.value:
                        self.owner = hwnd, pid
                        break
                    page.wait_for_timeout(50)
                if not self.owner:
                    raise RuntimeError()
                self.notify("专用 Edge 已连接，请在当前标签页打开网页。")
                try:
                    self._serve(page)
                finally:
                    browser.close()
        except Exception:
            self.notify("专用窗口已关闭或连接失败，请检查 Edge 及浏览器组件。")
        finally:
            self.owner = None

    def _serve(self, page):
        handle = batch = None
        while not page.is_closed():
            try:
                job = self.jobs.get(timeout=0.1)
            except queue.Empty:
                page.wait_for_timeout(10)
                continue
            if job is None:
                return
            ctx, row, check, deadline, out = job
            try:
                if (time.monotonic() > deadline or foreground() != ctx[:2] or
                        self.owner != ctx[:2] or len(page.context.pages) != 1):
                    raise RuntimeError()
                if row is None:
                    if handle:
                        handle.dispose()
                    batch = uuid.uuid4().hex
                    handle = page.evaluate_handle(SCAN)
                    items = handle.evaluate(LIST)
                    out.put({"D"+str(i): dict(record, index=i, batch=batch)
                             for i, record in enumerate(items)})
                else:
                    if batch != row["batch"]:
                        raise RuntimeError()
                    batch = None
                    check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError()
                    out.put(handle.evaluate(CLICK, dict(index=row["index"],
                        expires=(time.time()+min(remaining, 0.2))*1000)))
            except Exception:
                out.put(None)

    def _call(self, ctx, row=None, check=None):
        out = queue.Queue()
        self.jobs.put((ctx, row, check, time.monotonic()+0.45, out))
        try:
            return out.get(timeout=0.5)
        except queue.Empty:
            return None

    def scan(self, ctx):
        return self._call(ctx) or {}

    def click(self, ctx, row, check):
        if self._call(ctx, row, check) is not True:
            raise RuntimeError("页面变化或未能确认点击结果，请手动核对，未重试")
        return "已点击网页控件 " + row["name"]
