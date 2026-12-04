"""Local confirmation and assisted per-user pairing. Tk callbacks stay on GUI thread."""
import json
import queue
import threading
from pathlib import Path
from launcher.core import LauncherError
from launcher import pairing
from launcher.transport import rpc, parse_ticket


def background(root, work, done, failure):
    result = queue.Queue()
    def worker():
        try:
            result.put((True, work()))
        except LauncherError as error:
            result.put((False, str(error)))
        except Exception:
            result.put((False, 'Operação indisponível. Confira o pareamento e tente novamente.'))
    def poll():
        try:
            ok, value = result.get_nowait()
        except queue.Empty:
            root.after(100, poll)
            return
        (done if ok else failure)(value)
    threading.Thread(target=worker, daemon=True).start()
    root.after(100, poll)


def pairing_dialog(root):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    window = tk.Toplevel(root)
    window.title('Pareamento HML — usuário Windows atual')
    panel = ttk.Frame(window, padding=20)
    panel.pack(fill='both', expand=True)
    status = tk.StringVar(value='1. Exporte a solicitação. 2. Envie ao operador por canal confiável. 3. Importe o perfil aprovado.')
    active = pairing.load().get('active')
    if active:
        status.set('Pareado: ' + active['name'] + ' · ' + active['host'])
    ttk.Label(panel, textvariable=status, wraplength=650).pack(pady=12)
    def error(message):
        messagebox.showerror('Pareamento', message, parent=window)
    def safe(action):
        try:
            action()
        except LauncherError as exc:
            error(str(exc))
        except Exception:
            error('Arquivo inválido ou operação indisponível. Confira com o operador.')
    def export():
        destination = filedialog.asksaveasfilename(parent=window, defaultextension='.json', initialfile='launcher-request.json')
        if destination:
            if pairing.load().get('pending') and not messagebox.askyesno('Substituir solicitação?', 'A solicitação pendente anterior deixará de funcionar. Continuar?', parent=window):
                return
            request = pairing.new_request()
            Path(destination).write_text(json.dumps(request), encoding='utf-8')
            status.set('Solicitação pública exportada. Confira esta identidade com o operador: ' + pairing.fingerprint(request['public_key']))
    def import_approved():
        source = filedialog.askopenfilename(parent=window, filetypes=[('Perfil aprovado', '*.json')])
        if source:
            with open(source, 'rb') as stream:
                profile = json.loads(stream.read(8193))
            if not messagebox.askyesno('Confirmar origem do perfil',
                    'Este arquivo foi entregue pelo operador de HML por canal confiável? Não importe perfis obtidos apenas pelo painel HTTP.', parent=window):
                return
            pairing.import_profile(profile)
            status.set('Pareamento persistido para este usuário Windows. Registre dbatools:// na janela principal.')
    def revoke():
        profile = pairing.load().get('active')
        if not profile:
            raise LauncherError('Nenhum pareamento ativo neste perfil Windows.')
        if not messagebox.askyesno('Revogar pareamento', 'Revogar este dispositivo no servidor? Será necessário novo pareamento.', parent=window):
            return
        def finish(_):
            state = pairing.load()
            if state.get('active', {}).get('device_id') == profile['device_id']:
                state.pop('active', None)
                pairing.save(state)
            status.set('Pareamento revogado no servidor. Exporte nova solicitação para refazer.')
        background(window, lambda: rpc(profile, 'revoke'), finish, error)
    for label, action in [('Exportar solicitação', export), ('Importar perfil aprovado', import_approved), ('Revogar pareamento', revoke)]:
        ttk.Button(panel, text=label, command=lambda a=action: safe(a)).pack(fill='x', pady=4)


def open_ticket(root, uri, executable, status):
    from tkinter import messagebox
    from launcher.putty_lab import launch_saved, check_version, check_putty_defaults
    from launcher.core import validate_executable
    executable = validate_executable('ssh', executable)
    check_version(executable)
    check_putty_defaults()
    ticket = parse_ticket(uri)
    profile = pairing.load().get('active')
    if not profile:
        raise LauncherError('Pareie este usuário Windows com HML antes de abrir SSH.')
    def failure(message):
        status.set(message)
        messagebox.showerror('Abrir SSH', message, parent=root)
    def inspected(metadata):
        description = (f"Cliente: {metadata['client']}\nAmbiente: {metadata['environment']}\n"
                       f"Conexão: {metadata['connection']}\nDestino: {metadata['host']}:{metadata['port']}\n\n"
                       'Confirme o destino recebido pelo canal seguro. O PuTTY poderá pedir confirmação da identidade do servidor.')
        if not messagebox.askokcancel('Confirmar destino SSH', description, parent=root):
            status.set('Abertura cancelada. O ticket expirará automaticamente.')
            return
        def redeem_and_launch():
            secret = rpc(profile, 'redeem', ticket)
            try:
                # Never launch a destination different from the one the user confirmed.
                if any(secret.get(k) != value for k, value in metadata.items()):
                    raise LauncherError('Destino alterado. Gere uma nova solicitação.')
                return launch_saved(executable, metadata, secret)
            finally:
                secret.clear()
        background(root, redeem_and_launch,
                   lambda _: status.set('PuTTY iniciado com a credencial. Confira a conexão e eventuais alertas na janela do PuTTY.'), failure)
    status.set('Verificando solicitação pelo canal SSH de HML…')
    background(root, lambda: rpc(profile, 'inspect', ticket), inspected, failure)
