# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

A fork-and-go template for the **Scripps Research 2026 CBB Hackathon** (May 29 – June 1). It is mostly Markdown docs plus two Claude Code "context providers"; the only executable code is a bash smoke test and an optional Python smoke test. There is **no build system, package manager, or test framework** — don't look for one.

Participants fork this, drop their own project into a new subfolder (e.g. `my-project/`), and rely on the bundled AWS/HPC context to let Claude run infrastructure commands for them in plain English.

## The two context providers (this is the core architecture)

Claude's hackathon knowledge lives in two files that load by different mechanisms:

- **`.claude/commands/hackathon-aws.md`** — a *slash command*, invoked explicitly as `/hackathon-aws <request>`. It carries the entire AWS account context: account ID, region, all VPC/subnet/security-group/endpoint IDs, the launch AMI, the EC2 instance profile, EICE-based SSH, S3 conventions, and Bedrock inference-profile IDs. `$ARGUMENTS` at the bottom is where the user's request is injected.
- **`.claude/skills/scripps-garibaldi-hpc/SKILL.md`** — a *skill*, auto-loaded when a question matches its `description` frontmatter (Slurm, Garibaldi, sbatch, GPU jobs, etc.). It holds cluster-specific Slurm templates and login conventions.

When editing either file, you are editing Claude's behavior for hackathon participants. Keep them faithful to the real infrastructure — invented Slurm flags or stale AWS IDs will silently mislead users.

## Hard-coded infrastructure constants — keep these in sync

Concrete AWS values are duplicated across `hackathon-aws.md`, `test_skill.sh`, and `hello-world/hello_aws.py`. If any of these change, update **all three**:

- Account `127696279288`, region `us-west-2`, SSO start URL `https://d-9267e96a16.awsapps.com/start`
- Launch AMI `ami-00563078bca04e287`, subnet `subnet-0096ffc9c05bebab3`, EICE security group `sg-09d5ef7889a26f56a`, instance profile `hackathon-ec2-profile`
- Open-data test bucket `sea-ad-single-cell-profiling` (read via `--no-sign-request`)
- Bedrock requires **inference-profile IDs prefixed `us.`** (e.g. `us.anthropic.claude-haiku-4-5-20251001-v1:0`); a bare model ID will fail.

The **SSO profile name is a placeholder that differs by file** — `inewman-wsl` in `hackathon-aws.md`, `bgood-scripps` in `test_skill.sh` and `hello_aws.py`. This is expected: every user substitutes their own. Don't "fix" the mismatch; the docs tell users to tell Claude their profile once per session ("use profile `<yours>` for all AWS commands").

## The `/hackathon-aws` MCP gate

Before doing any AWS work, the slash command requires two awslabs MCP servers — `aws-pricing` and `aws-docs` — to be connected. If either is missing, the documented behavior is to **stop and emit the exact install instructions, then wait** for the user to restart Claude Code. Do not fall back to raw `aws` CLI for pricing/doc lookups (S3/EC2 ops always use the CLI — that's not a fallback). `aws-pricing` must be added with `-e AWS_PROFILE=… -e AWS_REGION=us-west-2` or it fails with `Unable to locate credentials`.

## Running the smoke tests

```bash
./test_skill.sh                 # full AWS test: SSO, S3 round-trip, EC2 launch+terminate
./test_skill.sh --no-ec2        # S3 only, no instance launch
./test_skill.sh --keep-bucket   # don't delete the test object at the end
bash -n hello-world/hello_hpc.slurm   # lint the Slurm script without submitting
```

```bash
# Optional Bedrock check (needs Python 3.10+)
pip install boto3 && python hello-world/hello_aws.py --profile <your-profile>
uv run --with boto3 hello-world/hello_aws.py --profile <your-profile>   # if you have uv
```

`test_skill.sh` records per-step PASS/FAIL (note: `set -u` only, not `-e`) and exits non-zero on any failure. **It launches a real `t3.micro` and always terminates it** — that is intended, but it is real billable AWS activity, so don't run it casually. Edit the `PROFILE`/`BUCKET` variables at the top before running. The script is written for macOS's stock **bash 3.2** (append-only arrays, no negative subscripts) — preserve that when editing.

## Conventions

- The HPC golden rule, repeated everywhere: **never run heavy work on Garibaldi login nodes** — submit to compute via `sbatch`/`srun`. Slurm scripts start with `cd "$SLURM_SUBMIT_DIR"` and use `module purge` / `module load`.
- Prefer a personal S3 bucket (`scrippsresearch-<name>-hackathon`) over writing into the shared `s3://scrippsresearch-hackathon/`.
- SSO tokens expire (~8–12h). The universal fix is `aws sso login --profile <profile>`; in a Claude session suggest the user run it as `! aws sso login --profile <profile>`.
