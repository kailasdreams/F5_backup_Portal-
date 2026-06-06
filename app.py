import streamlit as st
import json
import os
import time
import threading
import ftplib
import paramiko
import requests
import urllib3
import schedule
import base64
from datetime import datetime, timedelta
from pathlib import Path
import pandas as pd
import zipfile
import io
import hashlib

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ─── Paths & Storage ──────────────────────────────────────────────────────────
BASE_DIR   = Path(__file__).parent
DATA_FILE  = BASE_DIR / "devices.json"
CONFIG_FILE= BASE_DIR / "config.json"
LOG_FILE   = BASE_DIR / "backup_log.json"
BACKUP_DIR = BASE_DIR / "backups"
BACKUP_DIR.mkdir(exist_ok=True)

# ─── Helpers ──────────────────────────────────────────────────────────────────
def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            return default
    return default

def save_json(path, data):
    path.write_text(json.dumps(data, indent=2))

def mask_password(pw):
    return "●" * len(pw) if pw else ""

def ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def encrypt_pw(pw):
    """Simple base64 encode (not production-grade — use Vault/secrets manager in prod)."""
    return base64.b64encode(pw.encode()).decode()

def decrypt_pw(enc):
    try:
        return base64.b64decode(enc.encode()).decode()
    except Exception:
        return enc

# ─── Device CRUD ──────────────────────────────────────────────────────────────
def load_devices():
    return load_json(DATA_FILE, [])

def save_devices(devices):
    save_json(DATA_FILE, devices)

def load_config():
    return load_json(CONFIG_FILE, {
        "ftp_host": "", "ftp_port": 21, "ftp_user": "",
        "ftp_pass": "", "ftp_path": "/f5_backups",
        "schedule_time": "02:00", "schedule_enabled": False,
        "schedule_days": ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"]
    })

def save_config(cfg):
    save_json(CONFIG_FILE, cfg)

def load_logs():
    return load_json(LOG_FILE, [])

def save_log(entry):
    logs = load_logs()
    logs.insert(0, entry)
    logs = logs[:500]  # keep last 500
    save_json(LOG_FILE, logs)

# ─── F5 Backup Engine ─────────────────────────────────────────────────────────
def f5_backup_ucs(device, save_locally=True):
    """
    Trigger a UCS archive on F5 BIG-IP via iControl REST.
    Returns (success: bool, local_path: str|None, error: str|None, size_bytes: int)
    """
    host     = device["host"]
    username = device["username"]
    password = decrypt_pw(device["password"])
    device_id= device["id"]
    label    = device.get("label", host)

    filename = f"{label.replace(' ','_')}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.ucs"
    remote_ucs_path = f"/var/local/ucs/{filename}"

    session = requests.Session()
    session.auth    = (username, password)
    session.verify  = False
    base_url        = f"https://{host}/mgmt"

    try:
        # 1. Create UCS on device
        r = session.post(
            f"{base_url}/tm/sys/ucs",
            json={"command": "save", "name": filename},
            timeout=120
        )
        if r.status_code not in (200, 202):
            return False, None, f"UCS save failed: HTTP {r.status_code} — {r.text[:200]}", 0

        # Poll until file exists (max 90s)
        for _ in range(18):
            time.sleep(5)
            chk = session.get(f"{base_url}/tm/sys/ucs", timeout=30)
            if chk.ok:
                entries = chk.json().get("items", [])
                if any(e.get("apiRawValues", {}).get("filename", "").endswith(filename) for e in entries):
                    break

        # 2. Download UCS
        dl_url = f"{base_url}/shared/file-transfer/ucs-downloads/{filename}"
        dl = session.get(dl_url, stream=True, timeout=300)
        if not dl.ok:
            return False, None, f"Download failed: HTTP {dl.status_code}", 0

        local_path = BACKUP_DIR / filename
        size = 0
        with open(local_path, "wb") as f:
            for chunk in dl.iter_content(8192):
                f.write(chunk)
                size += len(chunk)

        # 3. Delete remote UCS to save space
        session.delete(f"{base_url}/tm/sys/ucs/{filename}", timeout=30)

        return True, str(local_path), None, size

    except requests.exceptions.ConnectionError as e:
        return False, None, f"Connection refused / unreachable: {e}", 0
    except requests.exceptions.Timeout:
        return False, None, "Request timed out (device may be busy)", 0
    except Exception as e:
        return False, None, str(e), 0

def upload_to_ftp(local_path, cfg):
    """Upload file to FTP server."""
    try:
        ftp = ftplib.FTP()
        ftp.connect(cfg["ftp_host"], int(cfg.get("ftp_port", 21)), timeout=30)
        ftp.login(cfg["ftp_user"], decrypt_pw(cfg["ftp_pass"]))
        ftp.set_pasv(True)
        remote_dir = cfg.get("ftp_path", "/f5_backups")
        try:
            ftp.mkd(remote_dir)
        except Exception:
            pass
        ftp.cwd(remote_dir)
        with open(local_path, "rb") as f:
            ftp.storbinary(f"STOR {Path(local_path).name}", f)
        ftp.quit()
        return True, None
    except Exception as e:
        return False, str(e)

def run_backup(device, cfg, manual=False, progress_cb=None):
    """Full backup cycle: F5 → local → (optional) FTP."""
    label = device.get("label", device["host"])
    if progress_cb:
        progress_cb(f"⏳ Connecting to **{label}** ({device['host']})…")

    ok, local_path, err, size = f5_backup_ucs(device)

    ftp_status = "N/A"
    ftp_err    = None

    if ok and cfg.get("ftp_host") and cfg.get("ftp_user"):
        if progress_cb:
            progress_cb(f"☁️ Uploading **{Path(local_path).name}** to FTP…")
        ftp_ok, ftp_err = upload_to_ftp(local_path, cfg)
        ftp_status = "✅ Uploaded" if ftp_ok else f"❌ {ftp_err}"

    log_entry = {
        "timestamp"  : ts(),
        "device_id"  : device["id"],
        "device_label": label,
        "host"       : device["host"],
        "status"     : "SUCCESS" if ok else "FAILED",
        "file"       : Path(local_path).name if local_path else None,
        "size_bytes" : size,
        "error"      : err,
        "ftp_status" : ftp_status,
        "trigger"    : "Manual" if manual else "Scheduled",
    }
    save_log(log_entry)
    return log_entry

# ─── Scheduler Thread ─────────────────────────────────────────────────────────
_scheduler_thread = None
_scheduler_stop   = threading.Event()

def scheduler_loop(cfg):
    devices = load_devices()
    for dev in devices:
        run_backup(dev, cfg)

def start_scheduler(cfg):
    global _scheduler_thread, _scheduler_stop
    _scheduler_stop.clear()
    schedule.clear()

    for day in cfg.get("schedule_days", []):
        getattr(schedule.every(), day.lower()).at(cfg["schedule_time"]).do(scheduler_loop, cfg)

    def _loop():
        while not _scheduler_stop.is_set():
            schedule.run_pending()
            time.sleep(30)

    _scheduler_thread = threading.Thread(target=_loop, daemon=True)
    _scheduler_thread.start()

def stop_scheduler():
    _scheduler_stop.set()
    schedule.clear()

# ─── Page: Devices ────────────────────────────────────────────────────────────
def page_devices():
    st.header("🖥️  Device Management")
    devices = load_devices()

    # ── Add / Edit ──
    with st.expander("➕  Add New Device", expanded=len(devices) == 0):
        with st.form("add_device"):
            c1, c2 = st.columns(2)
            label    = c1.text_input("Friendly Label *", placeholder="DC1-LTM-01")
            host     = c2.text_input("Hostname / IP *",  placeholder="192.168.1.1")
            username = c1.text_input("Username *",       placeholder="admin")
            password = c2.text_input("Password *",       type="password")
            notes    = st.text_input("Notes (optional)", placeholder="Primary LTM, Rack A")
            submitted = st.form_submit_button("Add Device", type="primary")
            if submitted:
                if not all([label, host, username, password]):
                    st.error("Label, Host, Username and Password are required.")
                else:
                    dev = {
                        "id"      : hashlib.md5(f"{host}{username}{ts()}".encode()).hexdigest()[:8],
                        "label"   : label,
                        "host"    : host,
                        "username": username,
                        "password": encrypt_pw(password),
                        "notes"   : notes,
                        "added"   : ts(),
                    }
                    devices.append(dev)
                    save_devices(devices)
                    st.success(f"✅ Device **{label}** added.")
                    st.rerun()

    # ── Table ──
    if not devices:
        st.info("No devices configured yet. Add one above.")
        return

    st.subheader(f"Registered Devices ({len(devices)})")
    for i, dev in enumerate(devices):
        with st.container():
            c1, c2, c3, c4, c5 = st.columns([3, 3, 2, 2, 1])
            c1.markdown(f"**{dev['label']}**  \n`{dev['host']}`")
            c2.markdown(f"👤 `{dev['username']}`  \n🔑 `{mask_password('xxx')}`")
            c3.markdown(f"📝 {dev.get('notes','—')}")
            c4.markdown(f"🕐 Added  \n`{dev.get('added','—')[:10]}`")
            if c5.button("🗑️", key=f"del_{dev['id']}", help="Remove device"):
                devices.pop(i)
                save_devices(devices)
                st.rerun()
            st.divider()

# ─── Page: Backup Schedule ────────────────────────────────────────────────────
def page_schedule():
    st.header("⏰  Backup Schedule")
    cfg = load_config()

    with st.form("schedule_form"):
        st.subheader("Scheduled Backup Window")
        c1, c2 = st.columns(2)
        sched_time = c1.time_input(
            "Daily backup time",
            value=datetime.strptime(cfg.get("schedule_time","02:00"), "%H:%M").time()
        )
        enabled = c2.toggle("Enable scheduled backups", value=cfg.get("schedule_enabled", False))

        days_all = ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"]
        days = st.multiselect("Run on days", days_all,
                              default=cfg.get("schedule_days", days_all))

        st.divider()
        st.subheader("☁️  FTP Destination")
        fc1, fc2 = st.columns(2)
        ftp_host = fc1.text_input("FTP Server", value=cfg.get("ftp_host",""), placeholder="ftp.example.com")
        ftp_port = fc2.number_input("Port", value=int(cfg.get("ftp_port", 21)), min_value=1, max_value=65535)
        fc3, fc4 = st.columns(2)
        ftp_user = fc3.text_input("FTP Username", value=cfg.get("ftp_user",""))
        ftp_pass = fc4.text_input("FTP Password", type="password",
                                   placeholder="(unchanged)" if cfg.get("ftp_pass") else "")
        ftp_path = st.text_input("Remote path", value=cfg.get("ftp_path","/f5_backups"))

        saved = st.form_submit_button("💾  Save Configuration", type="primary")
        if saved:
            cfg.update({
                "schedule_time"   : sched_time.strftime("%H:%M"),
                "schedule_enabled": enabled,
                "schedule_days"   : days,
                "ftp_host"        : ftp_host,
                "ftp_port"        : int(ftp_port),
                "ftp_user"        : ftp_user,
                "ftp_pass"        : encrypt_pw(ftp_pass) if ftp_pass else cfg.get("ftp_pass",""),
                "ftp_path"        : ftp_path,
            })
            save_config(cfg)
            if enabled:
                stop_scheduler()
                start_scheduler(cfg)
                st.success(f"✅ Scheduler enabled — daily at **{sched_time.strftime('%H:%M')}** on {', '.join(days)}.")
            else:
                stop_scheduler()
                st.info("Scheduler disabled.")

    # FTP test
    if cfg.get("ftp_host") and cfg.get("ftp_user"):
        if st.button("🔌  Test FTP Connection"):
            with st.spinner("Testing…"):
                ok, err = upload_to_ftp(
                    __file__,   # tiny file just to test connectivity
                    {**cfg, "ftp_path": cfg.get("ftp_path","/f5_backups")}
                )
            if ok:
                st.success("FTP connection successful!")
            else:
                st.error(f"FTP failed: {err}")

# ─── Page: Manual Backup ──────────────────────────────────────────────────────
def page_manual():
    st.header("▶️  Manual Backup")
    devices = load_devices()
    cfg     = load_config()

    if not devices:
        st.warning("No devices configured. Add devices first.")
        return

    device_labels = {d["id"]: f"{d['label']} ({d['host']})" for d in devices}
    selected_ids  = st.multiselect(
        "Select device(s) to back up",
        options=list(device_labels.keys()),
        format_func=lambda x: device_labels[x],
        default=list(device_labels.keys())
    )

    also_ftp = st.checkbox(
        "Also upload to FTP",
        value=bool(cfg.get("ftp_host")),
        disabled=not cfg.get("ftp_host")
    )
    save_local = st.checkbox("Save copy locally", value=True)

    if st.button("🚀  Start Manual Backup", type="primary", disabled=not selected_ids):
        selected_devs = [d for d in devices if d["id"] in selected_ids]
        results = []

        progress = st.progress(0)
        status   = st.empty()
        log_area = st.container()

        for idx, dev in enumerate(selected_devs):
            def cb(msg):
                status.markdown(msg)

            result = run_backup(dev, cfg if also_ftp else {}, manual=True, progress_cb=cb)
            results.append(result)
            progress.progress((idx + 1) / len(selected_devs))

            icon = "✅" if result["status"] == "SUCCESS" else "❌"
            with log_area:
                if result["status"] == "SUCCESS":
                    size_mb = result["size_bytes"] / (1024*1024)
                    st.success(f"{icon} **{result['device_label']}** — `{result['file']}` ({size_mb:.1f} MB) | FTP: {result['ftp_status']}")
                else:
                    st.error(f"{icon} **{result['device_label']}** — {result['error']}")

        status.empty()
        progress.empty()

        success_count = sum(1 for r in results if r["status"] == "SUCCESS")
        st.info(f"Completed: **{success_count}/{len(results)}** succeeded.")

        # Download bundle
        if save_local and success_count > 0:
            st.subheader("⬇️  Download Backup Files")
            for r in results:
                if r["status"] == "SUCCESS" and r["file"]:
                    fpath = BACKUP_DIR / r["file"]
                    if fpath.exists():
                        with open(fpath, "rb") as f:
                            st.download_button(
                                label=f"⬇️ {r['file']}",
                                data=f,
                                file_name=r["file"],
                                mime="application/octet-stream",
                                key=f"dl_{r['file']}"
                            )

# ─── Page: Reports ────────────────────────────────────────────────────────────
def page_reports():
    st.header("📊  Backup Reports")
    logs = load_logs()

    if not logs:
        st.info("No backup history yet.")
        return

    # ── KPI Row ──
    total   = len(logs)
    success = sum(1 for l in logs if l["status"] == "SUCCESS")
    failed  = total - success
    rate    = (success / total * 100) if total else 0

    # Last backup per device
    last_by_device = {}
    for l in logs:
        did = l.get("device_id","")
        if did not in last_by_device:
            last_by_device[did] = l

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Total Backups",  total)
    k2.metric("✅ Successful",  success)
    k3.metric("❌ Failed",      failed)
    k4.metric("Success Rate",   f"{rate:.1f}%")

    st.divider()

    # ── Per-Device Status Table ──
    st.subheader("Device Status Summary")
    rows = []
    devices = {d["id"]: d for d in load_devices()}
    for did, last in last_by_device.items():
        icon   = "✅" if last["status"] == "SUCCESS" else "❌"
        size   = f"{last['size_bytes']/(1024*1024):.1f} MB" if last.get("size_bytes") else "—"
        rows.append({
            "Status"     : f"{icon} {last['status']}",
            "Device"     : last.get("device_label", did),
            "Host"       : last.get("host","—"),
            "Last Backup": last["timestamp"],
            "File"       : last.get("file","—"),
            "Size"        : size,
            "FTP"        : last.get("ftp_status","—"),
            "Trigger"    : last.get("trigger","—"),
            "Error"      : last.get("error","") or "—",
        })

    df_summary = pd.DataFrame(rows)
    st.dataframe(df_summary, width='stretch', hide_index=True)

    st.divider()

    # ── Full Log ──
    st.subheader("Full Backup History")
    filter_status = st.selectbox("Filter by status", ["All", "SUCCESS", "FAILED"])
    filter_device = st.selectbox(
        "Filter by device",
        ["All"] + list({l.get("device_label","?") for l in logs})
    )

    filtered = logs
    if filter_status != "All":
        filtered = [l for l in filtered if l["status"] == filter_status]
    if filter_device != "All":
        filtered = [l for l in filtered if l.get("device_label") == filter_device]

    df_full = pd.DataFrame([{
        "Timestamp"  : l["timestamp"],
        "Device"     : l.get("device_label","—"),
        "Host"       : l.get("host","—"),
        "Status"     : f"{'✅' if l['status']=='SUCCESS' else '❌'} {l['status']}",
        "File"       : l.get("file","—"),
        "Size"       : f"{l.get('size_bytes',0)/(1024*1024):.1f} MB" if l.get("size_bytes") else "—",
        "FTP"        : l.get("ftp_status","—"),
        "Trigger"    : l.get("trigger","—"),
        "Error"      : l.get("error","") or "—",
    } for l in filtered])

    st.dataframe(df_full, width='stretch', hide_index=True, height=420)

    # Export
    csv = df_full.to_csv(index=False).encode()
    st.download_button(
        "⬇️  Export Report (CSV)",
        data=csv,
        file_name=f"f5_backup_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
        mime="text/csv"
    )

    st.divider()

    # ── Stored Backup Files ──
    st.subheader("📁  Stored Backup Files")
    files = sorted(BACKUP_DIR.glob("*.ucs"), key=os.path.getmtime, reverse=True)
    if not files:
        st.info("No local backup files stored.")
    else:
        for fp in files:
            c1, c2, c3 = st.columns([5, 2, 1])
            mtime = datetime.fromtimestamp(fp.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            size  = fp.stat().st_size / (1024*1024)
            c1.markdown(f"📦 `{fp.name}`  \n🕐 {mtime}")
            c2.markdown(f"**{size:.1f} MB**")
            with open(fp, "rb") as f:
                c3.download_button("⬇️", data=f, file_name=fp.name,
                                   mime="application/octet-stream", key=f"dl2_{fp.name}")

# ─── Main App ─────────────────────────────────────────────────────────────────
def main():
    st.set_page_config(
        page_title="F5 Backup Portal",
        page_icon="🔴",
        layout="wide",
        initial_sidebar_state="expanded"
    )

    # ── Sidebar nav ──
    with st.sidebar:
        st.markdown("""
        <div style='text-align:center; padding: 1rem 0 0.5rem 0;'>
            <span style='font-size:2.5rem;'>🔴</span>
            <h2 style='margin:0; color:#c00; font-family:monospace;'>F5 BACKUP</h2>
            <p style='margin:0; color:#888; font-size:0.8rem;'>BIG-IP Automation Portal</p>
        </div>
        """, unsafe_allow_html=True)
        st.divider()

        page = st.radio(
            "Navigation",
            ["🖥️  Devices", "⏰  Schedule & FTP", "▶️  Manual Backup", "📊  Reports"],
            label_visibility="collapsed"
        )

        st.divider()

        # Quick stats
        logs    = load_logs()
        devices = load_devices()
        cfg     = load_config()

        st.markdown("**Quick Stats**")
        st.caption(f"Devices: **{len(devices)}**")

        if logs:
            last = logs[0]
            icon = "✅" if last["status"] == "SUCCESS" else "❌"
            st.caption(f"Last backup: {icon} `{last['timestamp'][:16]}`")
            st.caption(f"Device: `{last.get('device_label','—')}`")
        else:
            st.caption("Last backup: —")

        sched_status = "🟢 Enabled" if cfg.get("schedule_enabled") else "🔴 Disabled"
        st.caption(f"Scheduler: {sched_status}")
        if cfg.get("schedule_enabled"):
            st.caption(f"Time: `{cfg.get('schedule_time','—')}`")

        st.divider()
        st.caption("Design and Develop by Kailas Pathade +917777050805")

    # ── Route ──
    if "Devices"   in page: page_devices()
    elif "Schedule" in page: page_schedule()
    elif "Manual"   in page: page_manual()
    elif "Reports"  in page: page_reports()

if __name__ == "__main__":
    main()