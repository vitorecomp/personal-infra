# `cloud/infra`: Terraform

| Root | What | How it is applied |
| :--- | :--- | :--- |
| [`envs/gcp-taiga`](./envs/gcp-taiga) → [`modules/gce-vm`](./modules/gce-vm) | GCE free-tier VM `personal-host` (blog + edge Caddy + GPU watch) and the restic backup bucket with its writer SA (`var.project_id`). The directory name, state prefix and `module.taiga_vm` address stay from the Taiga era on purpose: renaming them would replace the VM | **By hand** from a workstation: [documentation/vm-provisioning.md](../../documentation/vm-provisioning.md) |
| [`envs/oci-blog`](./envs/oci-blog) → [`modules/oci-vm`](./modules/oci-vm) | Spare OCI Always Free A1 VM (compartment `vitorecomp`; capacity retry loop running, not used by any stack yet) | **By hand**, same runbook |

CI (`ci.yml`) only runs `terraform fmt -check` and `terraform validate` for both roots. No workflow plans
or applies, and GitHub holds no cloud keys (no workflow reaches GCP). State for the VM roots lives in a
versioned GCS bucket (`$TF_STATE_BUCKET`, prefixes `vms/gcp-taiga` and `vms/oci-blog`).
