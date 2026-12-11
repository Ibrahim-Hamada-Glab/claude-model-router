"""Best-effort Windows toast for finished pipeline runs; a failed notification never raises."""
import os
import subprocess
import sys

TOAST_APP_ID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
NOTIFY_TIMEOUT_SECONDS = 15
MESSAGE_CHARS = 200


def toast_script(title, message):
    """PowerShell showing a two-line toast; title and message are read from env vars, never interpolated."""
    return (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02)\n"
        "$nodes = $xml.GetElementsByTagName('text')\n"
        "$nodes.Item(0).AppendChild($xml.CreateTextNode($env:ROUTER_TOAST_TITLE)) | Out-Null\n"
        "$nodes.Item(1).AppendChild($xml.CreateTextNode($env:ROUTER_TOAST_MESSAGE)) | Out-Null\n"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{TOAST_APP_ID}').Show($toast)\n"
    )


def notify(title, message, cfg):
    if not cfg.get("notify", {}).get("enabled") or sys.platform != "win32":
        return
    env = {**os.environ, "ROUTER_TOAST_TITLE": title, "ROUTER_TOAST_MESSAGE": message[:MESSAGE_CHARS]}
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", toast_script(title, message)],
                                env=env, timeout=NOTIFY_TIMEOUT_SECONDS, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"powershell exited {result.returncode}: {result.stderr.strip()[:MESSAGE_CHARS]}")
    except Exception as error:  # best effort: never change the run's result
        print(f"warning: notification failed: {error}", file=sys.stderr)
