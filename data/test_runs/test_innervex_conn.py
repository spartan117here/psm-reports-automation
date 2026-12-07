import requests

try:
    r = requests.get("http://192.168.5.213:4499/login.aspx", timeout=5)
    print("Innervex reachable, status:", r.status_code)
except Exception as e:
    print("Innervex check failed:", e)

