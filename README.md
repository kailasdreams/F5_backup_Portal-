Note :  We are not resposible for any data Loss please try in testing envirment then deploy for producation if any issue in script please inform to Owner details (Kailas Pathade 7777050805 kailasdreams@gmail.com)

# F5 BIG-IP Backup Automation Portal

A Streamlit-based web portal for automating F5 BIG-IP UCS backups across
multiple devices, with FTP upload, scheduling, and reporting.

---

## Features

| Feature | Details |
|---|---|
| Device Management | Add/remove BIG-IP devices with credentials |
| Scheduled Backups | Cron-style daily scheduler with day-of-week selection |
| FTP Upload | Auto-upload UCS files to any FTP server after backup |
| Manual Backup | Trigger on-demand backups with local download |
| Reports | Per-device status, full history, CSV export |
| Local Storage | All UCS files stored in `./backups/` |

---

## Prerequisites

- Python 3.9+
- F5 BIG-IP devices with iControl REST enabled (HTTPS port 443)
- Admin credentials on BIG-IP

---

## Installation

```bash
# Clone / copy the project
cd f5_backup_portal

# Install dependencies
pip install -r requirements.txt

# Run the portal
streamlit run app.py
```

Open browser at: **http://localhost:8501**

---

## Quick Start

1. **Devices tab** → Add your BIG-IP hostname/IP, username, password
2. **Schedule & FTP tab** → Set backup time, FTP destination, enable scheduler
3. **Manual Backup tab** → Trigger immediate backup and download locally
4. **Reports tab** → View history, success/fail status, download CSV

---

## F5 Prerequisites

Ensure the following on each BIG-IP:

```bash
# iControl REST must be enabled
tmsh modify sys httpd auth-pam-validate-ip off
tmsh modify sys httpd ssl-port 443
tmsh save sys config

# Admin user must have 'Administrator' role
tmsh list auth user admin
```

---

## Data Storage

| File | Purpose |
|---|---|
| `devices.json` | Registered device list (passwords base64-encoded) |
| `config.json` | FTP settings, scheduler config |
| `backup_log.json` | Backup history (last 500 entries) |
| `backups/*.ucs` | Downloaded UCS archive files |

> **Security Note:** Passwords are base64-encoded for storage only.
> For production use, integrate with HashiCorp Vault, CyberArk, or OS keyring.

---

## UCS Backup Process

1. POST to `/mgmt/tm/sys/ucs` → triggers UCS generation on device  
2. Poll until file appears in UCS list  
3. GET from `/mgmt/shared/file-transfer/ucs-downloads/{filename}` → streams file locally  
4. DELETE remote UCS to free device storage  
5. (Optional) Upload to FTP server  

---

## Troubleshooting

| Error | Fix |
|---|---|
| `Connection refused` | Check mgmt IP, ensure HTTPS/443 reachable |
| `HTTP 401` | Wrong credentials or account locked |
| `HTTP 403` | User lacks Administrator role |
| `Timeout` | Device busy; increase timeout or retry |
| `FTP failed` | Check FTP host/port/creds; test with FTP client |



Contact to Kailas Pathade 7777050805 kailasdreams@gmail.com for commercial  support 
