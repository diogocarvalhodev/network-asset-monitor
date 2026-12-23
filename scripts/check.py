import os
import subprocess
import sys
from uuid import uuid4


def check(*args: str) -> None:
    subprocess.run([sys.executable, "-m", *args], check=True)


def compose(project: str, *args: str) -> str:
    result = subprocess.run(
        ["docker", "compose", "--project-name", project, *args],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        output = result.stdout + result.stderr
        print("\n".join(output.splitlines()[-50:]), file=sys.stderr)
        result.check_returncode()
    return result.stdout.strip()


def main() -> None:
    check("ruff", "check", "--quiet")
    check("ruff", "format", "--check", "--quiet")
    check("mypy", "--no-error-summary", "app/")

    if os.environ.get("DATABASE_URL"):
        check("pytest", "-q")
        return

    project = f"netmon-check-{uuid4().hex}"
    check_failed = False
    try:
        compose(project, "up", "-d", "--wait", "--wait-timeout", "60", "db")
        address = compose(project, "port", "db", "5432")
        port = address.rsplit(":", 1)[1]
        os.environ["DATABASE_URL"] = (
            f"postgresql+psycopg://demo:demo_password@127.0.0.1:{port}/netmon"
        )
        check("pytest", "-q")
    except BaseException:
        check_failed = True
        raise
    finally:
        try:
            compose(project, "down", "--volumes", "--remove-orphans")
        except BaseException as cleanup_error:
            if not check_failed:
                raise
            print(f"Failed to clean up test database: {cleanup_error}", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
