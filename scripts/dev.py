"""One command for local work: fake AWS, tables, bot and web editor. Data is saved to local_data/."""
import os, pickle, secrets, socket, subprocess, sys, time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
BACKUP = ROOT / "local_data" / "dev_backup.pkl"
load_dotenv(ROOT / ".env")

import boto3


def clients():
    region = os.getenv("AWS_REGION") or "eu-north-1"
    return boto3.resource("dynamodb", region_name=region), boto3.client("s3", region_name=region)


def save(bucket):
    db, s3 = clients()
    data = {"tables": {}, "files": {}}
    for table in db.tables.all():
        page, items = table.scan(), []
        while True:
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                break
            page = table.scan(ExclusiveStartKey=page["LastEvaluatedKey"])
        data["tables"][table.name] = items
    if bucket:
        for obj in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
            data["files"][obj["Key"]] = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
    BACKUP.parent.mkdir(exist_ok=True)
    tmp = BACKUP.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(data))
    tmp.replace(BACKUP)


def restore(bucket):
    if not BACKUP.exists():
        return
    db, s3 = clients()
    data = pickle.loads(BACKUP.read_bytes())
    for name, items in data["tables"].items():
        for item in items:
            db.Table(name).put_item(Item=item)
    for key, body in data["files"].items():
        if bucket:
            s3.put_object(Bucket=bucket, Key=key, Body=body)
    print("Restored your saved data.")


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))  # sends nothing, only picks the Wi-Fi address
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def main():
    if not os.getenv("WEB_URL"):
        os.environ["WEB_URL"] = f"http://{lan_ip()}:8000"
    # The web server is visible on the Wi-Fi, so /webhook must not accept forged updates.
    if not os.getenv("TELEGRAM_WEBHOOK_SECRET"):
        os.environ["TELEGRAM_WEBHOOK_SECRET"] = secrets.token_hex(24)
    print("Product editor:", os.environ["WEB_URL"])
    endpoint = os.getenv("AWS_ENDPOINT_URL", "")
    local = "127.0.0.1" in endpoint or "localhost" in endpoint
    bucket = os.getenv("S3_BUCKET_NAME", "")
    if local:
        from moto.server import ThreadedMotoServer

        server = ThreadedMotoServer(ip_address="127.0.0.1", port=int(endpoint.rstrip("/").rsplit(":", 1)[1]), verbose=False)
        __import__("logging").getLogger("werkzeug").setLevel(40)
        server.start()
        subprocess.run([sys.executable, "scripts/create_tables.py"], cwd=ROOT, check=True)
        restore(bucket)
    procs = [subprocess.Popen([sys.executable, "-m", *args], cwd=ROOT) for args in
             (["app.main"], ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning"])]
    print("Running. Press Ctrl+C once to stop everything.")
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(5)
            if local:
                save(bucket)
        print("A program stopped. See the error above.")
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        if local:
            save(bucket)
            server.stop()
            print("Data saved.")


if __name__ == "__main__":
    main()
