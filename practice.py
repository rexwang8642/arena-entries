"""Run historical smoke (main.py) on the matching local no-model simulator."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("out"))
    args = parser.parse_args()
    simulator = Path("bin/aa-sim.exe" if os.name == "nt" else "bin/aa-sim").absolute()
    command = [simulator, "serve", "--bundle", "practice-season-1", "--out", args.out,
               "--listen", "127.0.0.1:0", "--no-llm"]
    entry = "aa-agent.exe" if os.name == "nt" else "aa-agent"
    agent = [Path(sys.executable).with_name(entry)]
    # Build both environments from scratch. Never forward parent credentials,
    # user Python settings or an upstream endpoint into offline practice.
    sim_env = {"NO_PROXY": "*"}
    if os.name == "nt":
        sim_env["SystemRoot"] = os.environ["SystemRoot"]
    with (
        tempfile.TemporaryDirectory(prefix="aa-starter-") as work,
        subprocess.Popen(command, env=sim_env, stdout=subprocess.PIPE, text=True) as sim,
    ):
        try:
            line = sim.stdout.readline()
            if not line.startswith("aa-sim listening on http://127.0.0.1:"):
                raise SystemExit("Local simulator failed to start")
            url = line.split()[3]
            agent_env = dict(
                sim_env, HOME=work, TMPDIR=work, PYTHONNOUSERSITE="1",
                AA_API_URL=url, AA_USE_LLM="0", AA_LLM_BASE_URL=url + "/llm",
                OPENAI_BASE_URL=url + "/llm/v1", ANTHROPIC_BASE_URL=url + "/llm",
            )
            subprocess.run(agent, env=agent_env, check=True)
            try:
                if sim.wait(timeout=10):
                    raise SystemExit("Local simulator failed")
            except subprocess.TimeoutExpired:
                raise SystemExit("Agent exited before finishing the simulation") from None
        finally:
            if sim.poll() is None:
                sim.kill()
    metrics = json.loads((args.out / "result.json").read_bytes())["metrics"]
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
