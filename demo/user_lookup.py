"""DEMO ONLY - deliberately unsafe code to test the PR review pipeline.
Do not merge. Every function below contains a known security bug."""
import pickle
import sqlite3
import subprocess


def find_user(db_path, username):
    conn = sqlite3.connect(db_path)
    # SQL injection: user input formatted straight into the query
    query = f"SELECT id, email FROM users WHERE name = '{username}'"
    return conn.execute(query).fetchall()


def calculate(expression):
    # Arbitrary code execution: eval on user input
    return eval(expression)


def ping(host):
    # Command injection: shell=True with user input
    return subprocess.check_output(f"ping -c 1 {host}", shell=True)


def load_profile(raw_bytes):
    # Unsafe deserialization of untrusted data
    return pickle.loads(raw_bytes)


def average(values):
    # Bug: crashes on an empty list
    return sum(values) / len(values)
