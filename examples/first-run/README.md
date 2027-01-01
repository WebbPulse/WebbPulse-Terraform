# first-run

A configuration with no AWS resources, for the first end to end run on staging,
started by hand. Pull request and push runs are exercised in
`WebbPulse/webbpulse-terraform-staging-e2e`, the staging end-to-end test
repository, which carries a copy of this configuration and the upload workflow
and which the staging GitHub App is installed on instead of this repository.
One `random_pet` and one output: enough to prove the runner unpacks the config, gets
the run role's credentials, takes the state lock and writes state, with a run role that
holds no permissions.

No backend block. The runner writes `zz_webbpulse_backend_override.tf` into the
working directory, so a config that declares its own backend would collide.
Leave the workspace's working directory empty; this config is the tarball root.

## Steps

1. Sign in at `https://staging.terraform.webbpulse.com/`.

2. Create a workspace. Engine `terraform`, engine version `1.16.4`, which is the
   version in `runner/versions.env`. Leave the run role empty: it cannot exist
   yet, because its trust policy names this workspace's id as the external id.
   Note the `ws-` id the response returns.

3. On the production control plane, set the `example_workspace_id` variable of the
   `WebbPulse-Terraform-staging` workspace to that id, then start a run and let it
   apply. The apply creates
   `webbpulse-terraform-staging-example-run-role` and returns its ARN as the
   `example_run_role_arn` output.

4. Set that ARN as `run_role_arn` on the workspace, through the UI or
   `PATCH /api/v1/workspaces/{id}`:

   ```bash
   curl -X PATCH "$API/api/v1/workspaces/$WS" \
     -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"run_role_arn":"'"$ROLE_ARN"'"}'
   ```

   The trust policy is proven by the first run rather than by a separate call:
   the control plane assumes the role at the start of every phase. After step 7,
   `GET /api/v1/workspaces/$WS/run-role/check` answers `"status": "connected"`
   once a run got past AssumeRole, or `"failed"` with what to fix:

   ```bash
   curl "$API/api/v1/workspaces/$WS/run-role/check" \
     -H "Authorization: Bearer $TOKEN"
   ```

5. Build the tarball from this directory. The upload is signed for
   `application/gzip`, so it must be gzipped, and the config has to sit at the
   root of the archive:

   ```bash
   tar -czf first-run.tar.gz -C examples/first-run .
   ```

6. Ask for a config version and upload. `size_bytes` is the ceiling signed into
   the URL, and every header the response returns is inside the signature, so
   the PUT must send each one exactly:

   ```bash
   SIZE=$(wc -c < first-run.tar.gz | tr -d ' ')
   curl -X POST "$API/api/v1/workspaces/$WS/config-versions" \
     -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' \
     -d "{\"size_bytes\": $SIZE}"

   curl -X PUT "$UPLOAD_URL" \
     -H 'Content-Type: application/gzip' \
     -H "Content-Length: $SIZE" \
     --data-binary @first-run.tar.gz
   ```

7. Start the run from the workspace's configuration versions tab, or
   `POST /api/v1/runs` with the workspace and config version ids. The plan runs
   under the read only session policy.

8. Confirm the run once the plan reports one resource to add. The apply runs
   under the role itself, writes state to
   `workspaces/<workspace_id>/terraform.tfstate` and prints the pet name.

## Cleanup

Leave `example_workspace_id` set while the workspace exists: clearing it removes
the run role, and the next run on that workspace fails to assume it.
