import sqlite3

conn = sqlite3.connect("state.db")
cur = conn.cursor()

cur.execute("""
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    name TEXT
)
""")

cur.execute("""
CREATE TABLE IF NOT EXISTS relationships (
    source_id TEXT,
    relationship TEXT,
    target_id TEXT
)
""")

cur.executemany(
    "INSERT OR IGNORE INTO nodes (id, name) VALUES (?, ?)",
    [
        ("sample-orders-service", "Sample Orders Service"),
        ("kafka", "Kafka"),
        ("sql-server", "SQL Server"),
        ("security-master", "Security Master"),
        ("openshift", "OpenShift"),
    ],
)

cur.executemany(
    "INSERT INTO relationships (source_id, relationship, target_id) VALUES (?, ?, ?)",
    [
        ("sample-orders-service", "USES", "kafka"),
        ("sample-orders-service", "STORES_IN", "sql-server"),
        ("sample-orders-service", "CALLS", "security-master"),
        ("sample-orders-service", "RUNS_ON", "openshift"),
    ],
)

conn.commit()
conn.close()

print("Created state.db")
