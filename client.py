"""
GUI 客户端 V2
带有服务器地址输入、连接历史和系统信息的客户端
"""
from src import qt_runtime as tk

import socket
import secrets
import select
import queue
import threading
import time
import sys
import os
import platform
from datetime import datetime
from pynput.mouse import Button
from pynput.keyboard import Key

# 添加src目录到路径
# 添加src目录到路径，使用 insert(1) 避免覆盖 sys.path[0] 且优先级高于 site-packages
import os
import sys
src_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'src')
if src_path not in sys.path:
    sys.path.insert(1, src_path)

from protocol import Protocol, MessageType
from connection_health import ConnectionHealth, DEGRADED_TIMEOUT, DISCONNECT_TIMEOUT, HEARTBEAT_INTERVAL
from desktop import DesktopController
from ui import MainView, GREEN, MUTED
from input_handler import InputHandler
from clipboard_sync import ClipboardSync
from config import Config
from file_transfer import FileTransfer, FileTransferController
from desktop_stream import COORD_MAX
from key_mapping import normalize_key_data


SERVER_PORT = 9999
RECONNECT_DELAYS_MS = (0, 500, 1000, 2000, 3000, 5000)


class ClientGUI:
    """客户端GUI类"""
    def __init__(self, parent=None):
        # 记录 Tk 主线程，用于确保所有 UI 更新在主线程执行
        self._ui_thread_id = threading.get_ident()
        self._ui_events = queue.SimpleQueue()
        self._ui_poll_id = None
        self._disconnect_pending = None

        self.is_standalone = False
        if parent is None:
            self.root = tk.Tk()
            self.root.title(f"输入设备共享 - 客户端 ({platform.system()})")
            self.root.geometry("750x550")
            self.is_standalone = True
            self.root.protocol("WM_DELETE_WINDOW", self.stop)
        else:
            self.root = parent
        
        # 客户端状态
        self.socket = None
        self.server_ip = ''
        self.connected = False
        self._retry_attempt = None
        self._retry_after_id = None
        self._health = None
        self._heartbeat_stop = None
        self._network_degraded = False
        self._desktop_supported = False
        self._file_token = ''
        self._sharing_supported = False
        self._receive_state_supported = False
        self._input_lock = threading.RLock()
        self._sharing = {'keyboard': False, 'mouse': False}
        self._receiving = {'keyboard': False, 'mouse': False}
        self._held_keys = {}
        self._held_buttons = set()
        self._remote_keys = {}
        self._remote_buttons = set()
        self._next_key_code = 0
        self._input_messages = queue.Queue(maxsize=256)
        self._input_sender_closed = threading.Event()
        threading.Thread(target=self._send_shared_inputs, daemon=True).start()
        
        # 输入处理器
        self.input_handler = InputHandler()
        self.clipboard_sync = None
        self.config = Config()  # 配置管理器
        
        # 获取屏幕尺寸
        self.screen_width = self.root.winfo_screenwidth()
        self.screen_height = self.root.winfo_screenheight()
        self.input_handler.set_screen_size(self.screen_width, self.screen_height)
        
        self.remote_screen_width = 3840
        self.remote_screen_height = 1080
        self._mouse_source_width = self.screen_width
        self._mouse_source_height = self.screen_height
        
        self.desktop = DesktopController(
            self.root, self.input_handler, self.log, on_active=self._stop_input_sharing,
            on_changed=self._update_desktop_button,
        )
        self.files = FileTransferController(
            self.root, self.log, self._ui, connection_health=self._connection_health)

        # 创建GUI
        self._create_gui()
        self._drain_ui()
    
    def _create_gui(self):
        self.view = MainView(self, 'client')

    def _update_history_list(self):
        """更新历史记录列表"""
        history = self.config.get_server_history()
        if history:
            values = [f"{h['name']} ({h['ip']})" for h in history]
            self.history_combo['values'] = values
    
    def _on_history_selected(self, event):
        """历史记录被选中"""
        selection = self.history_combo.get()
        if selection:
            # 提取IP地址
            ip = selection.split('(')[1].split(')')[0]
            self.server_entry.delete(0, tk.END)
            self.server_entry.insert(0, ip)
    
    def _ui(self, fn, connection=None):
        """确保在 Tk 主线程执行 UI 操作"""
        def apply():
            if connection is None or self.socket is connection:
                fn()
        if threading.get_ident() == self._ui_thread_id:
            apply()
        else:
            self._ui_events.put(apply)

    def _drain_ui(self):
        for _ in range(100):
            try:
                callback = self._ui_events.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except tk.TclError:
                pass
        if not self._input_sender_closed.is_set():
            if self.connected and platform.system() == 'Darwin':
                self.input_handler.check_mac_listeners(self._start_input_listeners, self.log)
            self._ui_poll_id = self.root.after(20, self._drain_ui)

    def _request_disconnect(self, connection, reason="主连接已中断"):
        if self.socket is not connection or self._disconnect_pending is connection:
            return
        self._disconnect_pending = connection
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        # 即使调用者在 GUI 线程，也等当前操作退出后再清理会话。
        self._ui_events.put(lambda: self._connection_lost(reason) if self.socket is connection else None)

    def log(self, message, level="INFO"):
        """添加日志"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        log_msg = f"[{timestamp}] {level}: {message}\n"

        def _do():
            try:
                self.log_text.insert(tk.END, log_msg)
                self.log_text.see(tk.END)
                if level != 'PERF':
                    self.bottom_status.config(text=message)
            except Exception:
                pass

        self._ui(_do)
    
    def update_clipboard_display(self, content):
        """更新剪贴板显示"""
        def _do():
            try:
                self.clipboard_text.delete(1.0, tk.END)
                self.clipboard_text.insert(1.0, content)
            except Exception:
                pass
        self._ui(_do)
    
    def update_info(self):
        """更新连接信息"""
        if self.connected:
            state = '连接不稳定' if self._network_degraded else '已连接'
        elif self._retry_attempt is not None:
            state = '正在重连'
        else:
            state = '连接中' if self.socket is not None else '未连接'
        info = f"""
客户端信息
{'='*50}
系统: {platform.system()} {platform.release()}
本地屏幕: {self.screen_width}x{self.screen_height}
状态: {state}

服务器信息
{'='*50}
"""
        if self.connected:
            info += f"地址: {self.server_ip}:{SERVER_PORT}\n"
            info += f"屏幕尺寸: {self.remote_screen_width}x{self.remote_screen_height}\n"
            rtt, jitter = self._health.snapshot()
            info += f"往返延迟: {rtt:.1f} ms\n" if rtt is not None else "往返延迟: 暂无测量\n"
            if jitter is not None:
                info += f"往返延迟抖动: {jitter:.1f} ms\n"
        
        def _do():
            try:
                self.info_text.delete(1.0, tk.END)
                self.info_text.insert(1.0, info)
                self.peer_label.config(
                    text=f"服务端 {self.server_ip}\n{self.remote_screen_width} × {self.remote_screen_height} · {state}"
                    if self.connected else f"服务端 {self.server_ip} · {state}"
                    if self.socket is not None or self._retry_attempt is not None else "尚未连接服务端")
            except Exception:
                pass
        self._ui(_do)
    
    def send_file(self):
        """发送文件到服务端"""
        if not self.connected:
            self.log("未连接到服务器！", "WARNING")
            return
        
        self.files.send_files(((self.socket, f"服务端 {self.server_ip}", self._file_token),))

    def _connection_health(self, connection):
        health = self._health
        return health if connection is self.socket else None

    def _update_desktop_button(self):
        busy = self.desktop.session is not None
        self.desktop_btn.config(
            text="结束投屏" if busy else "查看并控制",
            state=tk.NORMAL if busy or (self.connected and self._desktop_supported) else tk.DISABLED,
        )
        self._update_sharing_buttons()

    def _update_sharing_buttons(self):
        enabled = self.connected and self._sharing_supported and not self.desktop.active
        for device, button in (
                ('keyboard', self.keyboard_share_btn), ('mouse', self.mouse_share_btn)):
            receiving = self._receiving[device]
            button.config(text="被共享中" if receiving else "停止共享" if self._sharing[device] else "开始共享",
                          state=tk.NORMAL if enabled and not receiving else tk.DISABLED)
            getattr(self, device + '_target_label').config(
                text="来自服务端" if receiving else "共享到服务端" if self._sharing[device] else "未共享")
        self.sharing_label.config(text="投屏期间暂停本机输入共享" if self.desktop.active else "")

    def _queue_shared_input(self, data):
        connection = self.socket
        if connection is None:
            return
        try:
            self._input_messages.put_nowait((connection, data))
        except queue.Full:
            self._request_disconnect(connection)

    def _send_shared_inputs(self):
        while not self._input_sender_closed.is_set():
            try:
                connection, data = self._input_messages.get(timeout=0.2)
            except queue.Empty:
                continue
            if connection is not self.socket:
                continue
            try:
                Protocol.send_message(connection, Protocol.encode(MessageType.INPUT_SHARE, data))
            except OSError:
                self._request_disconnect(connection)

    def _toggle_input_sharing(self, device):
        if not self.connected or not self._sharing_supported or self.desktop.active or self._receiving[device]:
            return
        if device == 'mouse' and not self._sharing[device]:
            from qt_runtime import W
            width, ok = W.QInputDialog.getInt(self.root, '共享鼠标屏幕尺寸', '宽度', self._mouse_source_width, 1, 65535)
            if not ok:
                return
            height, ok = W.QInputDialog.getInt(self.root, '共享鼠标屏幕尺寸', '高度', self._mouse_source_height, 1, 65535)
            if not ok:
                return
            if (not self.connected or not self._sharing_supported or self.desktop.active
                    or self._receiving[device] or self._sharing[device]):
                return
            self._mouse_source_width, self._mouse_source_height = width, height
        with self._input_lock:
            if self._sharing[device]:
                self._sharing[device] = False
                self._queue_shared_input({'kind': 'stop', 'device': device})
                if device == 'keyboard':
                    self._held_keys.clear()
                else:
                    self._held_buttons.clear()
            else:
                self._queue_shared_input({'kind': 'start', 'device': device})
        self._update_sharing_buttons()

    def _stop_input_sharing(self):
        with self._input_lock:
            for device in self._sharing:
                if self._sharing[device]:
                    self._queue_shared_input({'kind': 'stop', 'device': device})
                self._sharing[device] = False
            self._held_keys.clear()
            self._held_buttons.clear()
        self._ui(self._update_sharing_buttons)

    def _receive_sharing_state(self, data, connection=None):
        if not isinstance(data, dict) or data.get('kind') != 'state':
            return
        device = data.get('device')
        if device not in self._sharing or type(data.get('active')) is not bool:
            return
        with self._input_lock:
            if connection is not None and connection is not self.socket:
                return
            if data.get('receiving') is True:
                if not self._receive_state_supported:
                    return
                self._receiving[device] = data['active']
                if data['active']:
                    if self._sharing[device]:
                        self._queue_shared_input({'kind': 'stop', 'device': device})
                    self._sharing[device] = False
                    if device == 'keyboard':
                        self._held_keys.clear()
                    else:
                        self._held_buttons.clear()
                self._ui(self._update_sharing_buttons)
                return
            active = data['active'] and not self.desktop.active
            self._sharing[device] = active
            if data['active'] and not active:
                self._queue_shared_input({'kind': 'stop', 'device': device})
            if not active:
                if device == 'keyboard':
                    self._held_keys.clear()
                else:
                    self._held_buttons.clear()
        self._ui(self._update_sharing_buttons)

    def toggle_desktop(self):
        if self.desktop.session is not None:
            self.desktop.end()
        elif self.connected and self._desktop_supported and self.socket is not None:
            self.desktop.request(self.socket, f"服务端 {self.server_ip}")
    

    def send_text_message(self):
        """发送文本消息"""
        if not self.connected:
            return
        
        message = self.message_entry.get().strip()
        if not message:
            return
        
        try:
            # 发送消息
            msg = Protocol.encode(MessageType.TEXT_MESSAGE, {'content': message, 'sender': 'client'})
            Protocol.send_message(self.socket, msg)
            
            # 显示在消息区域
            self.add_message_to_display(f"我: {message}", "client")
            
            # 清空输入框
            self.message_entry.delete(0, tk.END)
        except Exception as e:
            self.log(f"发送消息失败: {e}", "ERROR")
    
    def add_message_to_display(self, message, sender):
        """添加消息到显示区域"""
        timestamp = datetime.now().strftime("%H:%M:%S")

        def _do():
            try:
                self.message_text.config(state='normal')

                if sender == 'client':
                    self.message_text.insert(tk.END, f"[{timestamp}] {message}\n", 'client')
                    self.message_text.tag_config('client', foreground='blue')
                else:
                    self.message_text.insert(tk.END, f"[{timestamp}] {message}\n", 'server')
                    self.message_text.tag_config('server', foreground='green')

                self.message_text.see(tk.END)
                self.message_text.config(state='disabled')
            except Exception:
                pass

        self._ui(_do)
    
    def connect_to_server(self):
        if self.socket is not None or self._retry_attempt is not None:
            return
        address = self.server_entry.get().strip()
        if not address:
            self.log("请输入服务器地址！", "WARNING")
            return
        self.server_ip = address
        self._start_connection()

    def _start_connection(self):
        self._retry_after_id = None
        retrying = self._retry_attempt is not None
        try:
            connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        except OSError as exc:
            self._connection_lost(f"创建连接失败：{exc}")
            return
        self.socket = connection
        self.connect_btn.config(state=tk.DISABLED, text="重连中" if retrying else "连接中")
        self.disconnect_btn.config(state=tk.NORMAL)
        self.status_label.config(text="● 正在重连" if retrying else "● 连接中", foreground="orange")
        self.update_info()
        threading.Thread(target=self._connect, args=(connection, self.server_ip), daemon=True).start()

    def _connect(self, connection, address):
        try:
            connection.settimeout(6)
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            try:
                if sys.platform.startswith('linux'):
                    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 5)
                    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 3)
                    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
                elif sys.platform == 'win32':
                    connection.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 5000, 3000))
                elif sys.platform == 'darwin':
                    connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, 'TCP_KEEPALIVE', 0x10), 5)
            except (AttributeError, OSError):
                pass
            connection.connect((address, SERVER_PORT))
            response = Protocol.receive_message(connection, max_size=65536)
            if not response or response[0] != MessageType.SCREEN_INFO or not isinstance(response[1], dict):
                raise ValueError("服务端未返回屏幕信息")
            data = response[1]
            if any(type(data.get(axis)) is not int or data[axis] <= 0 for axis in ('width', 'height')):
                raise ValueError("服务端屏幕尺寸无效")
            screen_data = {
                'width': self.screen_width,
                'height': self.screen_height,
                'desktop': True,
                'name': socket.gethostname(),
                'system': f"{platform.system()} {platform.release()}"
            }
            if data.get('input_receive_state') is True:
                screen_data['input_receive_state'] = True
            token = secrets.token_hex(32) if data.get('files') is True else ''
            if token:
                screen_data['file_token'] = token
            Protocol.send_message(connection, Protocol.encode(MessageType.SCREEN_INFO, screen_data))
            connection.settimeout(DISCONNECT_TIMEOUT)

            health = ConnectionHealth()
            ready = threading.Event()

            def activate():
                try:
                    self._on_connected(connection, data, token, health)
                    ready.set()
                except (OSError, RuntimeError, tk.TclError) as exc:
                    self._request_disconnect(connection, f"启动连接失败：{exc}")

            self._ui(activate, connection)
            while self.socket is connection:
                if ready.wait(0.1):
                    if self.socket is connection:
                        self._receive_loop(connection, health)
                    return
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._request_disconnect(connection, f"主连接错误：{exc}")

    def _on_connected(self, connection, data, token, health):
        recovered = self._retry_attempt is not None
        self.remote_screen_width = data['width']
        self.remote_screen_height = data['height']
        self._desktop_supported = data.get('desktop') is True
        self._sharing_supported = data.get('input_sharing') is True
        self._receive_state_supported = data.get('input_receive_state') is True
        self._file_token = token
        self._health = health
        self._heartbeat_stop = threading.Event()
        self.connected = True

        self.clipboard_sync = ClipboardSync(
            lambda content: self._on_clipboard_change(content, connection), publish_initial=False)
        self.clipboard_sync.start()
        self._start_input_listeners()

        self.status_label.config(text="● 已连接", foreground=GREEN)
        self.connect_btn.config(state=tk.DISABLED, text="连接")
        self.send_msg_btn.config(state=tk.NORMAL)
        self.send_file_btn.config(state=tk.DISABLED if token else tk.NORMAL)
        self._update_desktop_button()
        self.update_info()
        if not recovered:
            try:
                self.config.add_server_history(self.server_ip, self.server_ip)
                self._update_history_list()
            except (KeyError, TypeError, AttributeError) as exc:
                self.log(f"连接历史无法更新：{exc}", "WARNING")
        self._retry_attempt = 0
        self.log("已重新连接到服务器" if recovered else "已连接到服务器", "SUCCESS")
        threading.Thread(target=self._heartbeat_loop,
                         args=(connection, self._health, self._heartbeat_stop), daemon=True).start()

    def stop(self):
        """完全停止客户端"""
        self._input_sender_closed.set()
        if self._ui_poll_id is not None:
            self.root.after_cancel(self._ui_poll_id)
            self._ui_poll_id = None
        self.files.close()
        self.disconnect()
        self.desktop.close()
        if hasattr(self, 'input_handler'):
            self.input_handler.stop_listeners()
            
        import sys
        if getattr(self, 'is_standalone', False):
            try:
                self.root.destroy()
            except:
                pass
            sys.exit(0)
            
    def disconnect(self):
        """主动断开，同时取消自动重连。"""
        if self._retry_after_id is not None:
            self.root.after_cancel(self._retry_after_id)
            self._retry_after_id = None
        self._retry_attempt = None
        self._clear_connection()
        self._show_disconnected()
        self.log("已断开连接")

    def _clear_connection(self):
        connection, self.socket = self.socket, None
        self._disconnect_pending = None
        self.connected = False
        if self._heartbeat_stop is not None:
            self._heartbeat_stop.set()
            self._heartbeat_stop = None
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        self._desktop_supported = False
        self._sharing_supported = False
        self._receive_state_supported = False
        self._file_token = ''
        self._health = None
        self._network_degraded = False
        self.desktop.end(notify_peer=False)
        with self._input_lock:
            self._stop_input_sharing()
            for data in self._remote_keys.values():
                self.input_handler.simulate_key_release(
                    dict(data, cancelled=True) if data.get('name') == 'caps_lock' else data)
            for button in self._remote_buttons:
                self.input_handler.simulate_mouse_click(button, False)
            self._remote_keys.clear()
            self._remote_buttons.clear()
            self.input_handler.reset_remote_modifiers()
            self._receiving = {'keyboard': False, 'mouse': False}

        if self.clipboard_sync:
            self.clipboard_sync.stop()
            self.clipboard_sync = None
        self.send_msg_btn.config(state=tk.DISABLED)
        self.send_file_btn.config(state=tk.DISABLED)
        self._update_desktop_button()

    def _show_disconnected(self):
        self.status_label.config(text="● 未连接", foreground=MUTED)
        self.disconnect_btn.config(state=tk.DISABLED)
        self.connect_btn.config(state=tk.NORMAL, text="连接")
        self.update_info()

    def _connection_lost(self, reason):
        self._clear_connection()
        if self._retry_attempt is None:
            self._show_disconnected()
            self.log(reason, "WARNING")
            return

        delay = RECONNECT_DELAYS_MS[self._retry_attempt]
        self._retry_attempt = min(self._retry_attempt + 1, len(RECONNECT_DELAYS_MS) - 1)
        self.status_label.config(text="● 正在重连", foreground="orange")
        self.connect_btn.config(state=tk.DISABLED, text="重连中")
        self.update_info()
        self.log(f"{reason}，{'即将' if not delay else f'{delay / 1000:g} 秒后'}重连", "WARNING")
        self._retry_after_id = self.root.after(delay, self._start_connection)

    def _heartbeat_loop(self, connection, health, stopped):
        while not stopped.is_set() and self.socket is connection:
            try:
                Protocol.send_message(connection, Protocol.encode(MessageType.HEARTBEAT, health.ping()))
            except OSError:
                self._request_disconnect(connection, "心跳发送失败")
                return
            stopped.wait(HEARTBEAT_INTERVAL)

    def _start_input_listeners(self):
        """启动输入监听"""
        if not self.connected:
            return
        self.input_handler.start_mouse_listener(
            on_move=self._on_mouse_move,
            on_click=self._on_mouse_click,
            on_scroll=self._on_mouse_scroll
        )
        self.input_handler.start_keyboard_listener(
            on_press=self._on_key_press,
            on_release=self._on_key_release
        )
    
    def _on_mouse_move(self, x, y):
        with self._input_lock:
            if self._sharing['mouse'] and not self.desktop.active:
                self._queue_shared_input({'device': 'mouse', 'kind': 'move', **self._shared_point(x, y)})

    def _shared_point(self, x, y):
        return {
            'x': max(0, min(COORD_MAX, int(x * COORD_MAX / max(1, self._mouse_source_width - 1)))),
            'y': max(0, min(COORD_MAX, int(y * COORD_MAX / max(1, self._mouse_source_height - 1)))),
        }
    
    def _on_mouse_click(self, x, y, button, pressed):
        with self._input_lock:
            if not self._sharing['mouse'] or self.desktop.active:
                return
            name = 'left' if button == Button.left else 'right' if button == Button.right else 'middle'
            if pressed:
                self._held_buttons.add(name)
            elif name not in self._held_buttons:
                return
            else:
                self._held_buttons.remove(name)
            self._queue_shared_input({'device': 'mouse', 'kind': 'click', 'button': name,
                                      'pressed': pressed, **self._shared_point(x, y)})
    
    def _on_mouse_scroll(self, x, y, dx, dy):
        with self._input_lock:
            if self._sharing['mouse'] and not self.desktop.active:
                self._queue_shared_input({'device': 'mouse', 'kind': 'scroll',
                    'dx': max(-10, min(10, int(dx))), 'dy': max(-10, min(10, int(dy))),
                    **self._shared_point(x, y)})
    
    def _on_key_press(self, key):
        if self.desktop.forward_caps(key, True):
            return
        with self._input_lock:
            if not self._sharing['keyboard'] or self.desktop.active:
                return
            identity = str(key)
            if identity not in self._held_keys:
                self._next_key_code = (self._next_key_code + 1) & 0xffffffff
                self._held_keys[identity] = self._next_key_code, InputHandler.serialize_key(key)
            code, payload = self._held_keys[identity]
            self._queue_shared_input({'device': 'keyboard', 'kind': 'key',
                                      'code': code, 'key': payload, 'pressed': True})
    
    def _on_key_release(self, key):
        if self.desktop.forward_caps(key, False):
            return
        with self._input_lock:
            held = self._held_keys.pop(str(key), None)
            if held and self._sharing['keyboard']:
                data = {'device': 'keyboard', 'kind': 'key', 'code': held[0], 'pressed': False}
                payload = InputHandler.serialize_key(key)
                if 'caps_time_ms' in payload:
                    data['caps_time_ms'] = payload['caps_time_ms']
                self._queue_shared_input(data)
    
    def _on_clipboard_change(self, content, connection=None):
        """剪贴板变化事件"""
        connection = self.socket if connection is None else connection
        if connection is None or self.socket is not connection:
            return
        data = {'content': content, 'text': True}
        msg = Protocol.encode(MessageType.CLIPBOARD, data)
        try:
            Protocol.send_message(connection, msg)
            self.log(f"剪贴板已同步: {content[:30]}...")
            self._ui(lambda: self.update_clipboard_display(content), connection)
        except:
            pass
    
    def _receive_loop(self, connection, health):
        last_receive = time.monotonic()
        degraded = False
        while self.socket is connection:
            now = time.monotonic()
            elapsed = now - last_receive
            if elapsed >= DISCONNECT_TIMEOUT:
                self._request_disconnect(connection, "服务端心跳超时")
                return
            if elapsed >= DEGRADED_TIMEOUT and not degraded:
                degraded = True
                self._ui(lambda: self._update_network_status(True), connection)
            ready, _, _ = select.select([connection], [], [], 0.25)
            if not ready:
                continue
            result = Protocol.receive_message(connection)
            if not result:
                self._request_disconnect(connection, "服务端连接已关闭或读取超时")
                return
            if self.socket is not connection:
                return
            last_receive = time.monotonic()
            if degraded:
                degraded = False
                self._ui(lambda: self._update_network_status(False), connection)
            msg_type, data = result
            if msg_type == MessageType.HEARTBEAT:
                reply = health.receive(data)
                if reply is not None:
                    Protocol.send_message(connection, Protocol.encode(MessageType.HEARTBEAT, reply))
                self._ui(self.update_info, connection)
            elif isinstance(data, dict):
                self._handle_message(msg_type, data, connection)

    def _update_network_status(self, degraded):
        self._network_degraded = degraded
        self.status_label.config(text="● 连接不稳定" if degraded else "● 已连接",
                                 foreground="orange" if degraded else GREEN)
        self.update_info()

    def _handle_message(self, msg_type, data, connection):
        """处理接收到的消息"""
        if connection is not self.socket:
            return
        if msg_type == MessageType.INPUT_SHARE:
            if connection is self.socket and self._sharing_supported:
                self._receive_sharing_state(data, connection)
        elif msg_type == MessageType.FILE_CHANNEL:
            if connection is not None and connection is self.socket and self._file_token:
                if isinstance(data, dict) and data.get('ready') is True:
                    self._ui(lambda: self.send_file_btn.config(state=tk.NORMAL), connection)
        elif msg_type == MessageType.FILE_OFFER:
            if connection is not None and connection is self.socket and self._file_token:
                self.files.receive_offer(connection, self._file_token, f"服务端 {self.server_ip}", data)
        elif msg_type in (MessageType.DESKTOP_REQUEST, MessageType.DESKTOP_RESPONSE,
                          MessageType.DESKTOP_STOP, MessageType.DESKTOP_AUDIO):
            if connection is not None and connection is self.socket and self._desktop_supported:
                self.desktop.receive(connection, f"服务端 {self.server_ip}", msg_type, data)

        elif msg_type in (MessageType.MOUSE_MOVE, MessageType.MOUSE_CLICK, MessageType.MOUSE_SCROLL,
                          MessageType.KEY_PRESS, MessageType.KEY_RELEASE):
            is_key = msg_type in (MessageType.KEY_PRESS, MessageType.KEY_RELEASE)
            if is_key:
                data = {**data, **normalize_key_data(data, platform.system())}
            if is_key and sys.platform == 'darwin' and data.get('name') == 'caps_lock':
                # 切换输入法会访问主线程。放到 GUI 执行，同时保持后续按键的顺序。
                applied = threading.Event()

                def apply_caps():
                    try:
                        self._apply_remote_input(msg_type, data)
                    finally:
                        applied.set()

                self._ui(apply_caps, connection)
                while self.socket is connection and not applied.wait(0.05):
                    pass
            else:
                with self._input_lock:
                    if connection is self.socket:
                        self._apply_remote_input(msg_type, data)

        elif msg_type == MessageType.CLIPBOARD:
            content = data.get('content')
            if not isinstance(content, str):
                return  # 无文本的剪贴板消息不能中断输入共享连接。
            if content.startswith("FILE:") and data.get('text') is not True:
                # 文件传输
                file_info_json = content[5:]
                FileTransfer.receive_file(file_info_json, self.log, self.root)
            else:
                # 普通剪贴板
                clipboard = self.clipboard_sync
                if clipboard is None or connection is not self.socket:
                    return
                clipboard.set_clipboard(content)
                self.log(f"接收剪贴板: {content[:30]}...")
                self._ui(lambda: self.update_clipboard_display(content), connection)
    
        
        elif msg_type == MessageType.TEXT_MESSAGE:
            content = data['content']
            self.add_message_to_display(f"服务端: {content}", "server")
            self.log(f"收到消息: {content[:30]}...")
    
    def _apply_remote_input(self, msg_type, data):
        if msg_type == MessageType.MOUSE_MOVE:
            if not data.get('force') or data.get('move_cursor', True):
                self.input_handler.simulate_mouse_move(data['x'], data['y'])
        elif msg_type == MessageType.MOUSE_CLICK:
            button = data['button']
            if button not in ('left', 'right', 'middle'):
                return
            if data['pressed']:
                self._remote_buttons.add(button)
            else:
                self._remote_buttons.discard(button)
            self.input_handler.simulate_mouse_click(button, data['pressed'])
        elif msg_type == MessageType.MOUSE_SCROLL:
            self.input_handler.simulate_mouse_scroll(data['dx'], data['dy'])
        else:
            key_type = data.get('type')
            value = data.get({'char': 'char', 'special': 'name', 'vk': 'vk'}.get(key_type, ''))
            if not isinstance(value, (str, int)):
                return
            identity = key_type, value
            if msg_type == MessageType.KEY_PRESS:
                self._remote_keys.setdefault(identity, data)
                if key_type == 'char' and value in ('c', 'C', 'v', 'V'):
                    with self.input_handler.keyboard_controller.modifiers as modifiers:
                        if Key.cmd in modifiers:
                            self.log(f"收到组合键 Command+{value.upper()}")
                self.input_handler.simulate_key_press(data)
            else:
                self._remote_keys.pop(identity, None)
                self.input_handler.simulate_key_release(data)

    def run(self):
        """运行GUI"""
        self.root.mainloop()


if __name__ == '__main__':
    app = ClientGUI()
    app.run()
