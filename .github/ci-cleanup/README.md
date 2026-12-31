# CI resource cleanup

The [cleanup workflow](https://github.com/azimuth-cloud/azimuth-config/actions/workflows/cleanup-ci-resources.yml) deletes old OpenStack resources and CI deploy keypairs on Leafcloud.
It runs every two hours at eight minutes past the hour (UTC) using the `leafcloud` profile from the `OS_CLOUDS` secret.
To run it manually, select **Run workflow** on the default branch (`devel`).
A manual run applies the same deletion rules as a scheduled run.
The run summary shows what was selected, what was deleted and any errors.

## Run the script locally

From the repository root, use Python 3.12 and install the OpenStack SDK.

```sh
python -m pip install 'openstacksdk>=4,<5'
```

Set `OS_CLOUD` to the CI profile in your `clouds.yaml`.
The script uses the Compute, Block Storage, Network and Load Balancer APIs.

```sh
export OS_CLOUD=leafcloud

# Preview project resources.
python .github/ci-cleanup/cleanup-ci-resources

# Preview the current user's CI deploy keypairs.
python .github/ci-cleanup/cleanup-ci-resources --list-keypairs
```

A preview lists resources that qualify now.
During deletion, a floating IP (FIP) can also qualify once its server is gone.

To delete resources, run the script with the flags for the scope you want.

| Flags                                      | Deletes                                        |
| ------------------------------------------ | ---------------------------------------------- |
| `--delete-resources`                       | Eligible project resources, excluding keypairs |
| `--delete-all-keypairs`                    | Eligible CI deploy keypairs only               |
| `--delete-resources --delete-all-keypairs` | Both, as in the workflow                       |

## Deletion rules

Servers, load balancers and CI deploy keypairs must be at least **six hours** old.
The other resources below have a **24-hour** age limit, with exceptions for [resources released during cleanup](#cleanup-order-and-retries).

| Resource        | Additional conditions                                                                                                                            |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Servers         | `ACTIVE`, `BUILD`, `ERROR` or `SHUTOFF`, unlocked, with no task in progress except deletion. Attached volumes must have no snapshots or backups. |
| Load balancers  | Provisioning status is `ACTIVE` or `ERROR`. Octavia deletes the load balancer and its listeners and pools together.                              |
| Keypairs        | The name starts with `azimuth-`, contains lowercase `ci` and ends in `-deploy`. See [Keypair scope](#keypair-scope).                             |
| Floating IPs    | No port, router or fixed IP association.                                                                                                         |
| Volumes         | `available`, with no Cinder or Nova attachment, snapshot or backup.                                                                              |
| Ports           | `DOWN`, with no owner, attached device or trunk. No server or load balancer uses it. Any attached FIPs must qualify for release.                 |
| Security groups | No port uses the group. References from other groups must clear before deletion.                                                                 |
| Routers         | No FIPs or custom routes. Connected subnets must be unused and unprotected.                                                                      |
| Subnets         | No workload ports or load balancer references. Neutron-managed DHCP ports can remain.                                                            |
| Networks        | No ports, subnets or load balancer VIP references.                                                                                               |

Cleanup normally measures age from `updated_at`.
Keypairs, networks, subnets and security groups use `created_at`, as do servers in `ERROR` or with a deletion task.
Load balancers, FIPs, volumes, ports and routers fall back to `created_at` if the update time is missing.
Timestamps without a timezone are read as UTC.
Cleanup skips a resource if it cannot determine its age.

A running test can lose an `ACTIVE` server once it reaches the age limit.
A load balancer can also qualify while serving traffic because requests do not change its update time.

For ports, `binding_host_id` must be empty, `binding_profile` must be an empty object and `binding_vif_type` must be `unbound` or `binding_failed`.
Leafcloud sometimes returns `null` for all three fields, which cleanup accepts if the other port checks pass.
For Neutron deletes, cleanup checks the resource revision and skips the resource if conditional deletion is unavailable.

### Protected resources

Cleanup keeps the `portal-internal` network, the `portal-router` router, the `SSH` security group and the `azimuth-stackhpc-large-deploy` keypair.
It also keeps shared security groups, security groups named `default` in any letter case, and shared, external or default networks.
Keeping a network also keeps its subnets.
Unused workload ports on that network can still qualify for cleanup.
Snapshots, backups, server groups and Glance images are outside the scope of this script.

A rule in a protected security group also protects the group it references.
When one unused group references another, the rule disappears with the group that owns it.
The referenced group may have to wait until the next run.
Cleanup removes individual rules only to break a cycle when every group in it is eligible and no group outside it refers to it.

### Keypair scope

Nova keypairs belong to the authenticated OpenStack user and can be used across projects.
Run keypair cleanup with an account whose keys are used exclusively in the CI project.
A server reference does not protect a keypair from cleanup.
Existing VMs keep their installed SSH keys, but a later deployment that needs the same keypair must recreate it.

## Cleanup order and retries

```text
Servers -> Load balancers -> Floating IPs -> Volumes -> Ports
        -> Security groups -> Routers -> Subnets -> Networks -> Keypairs
```

Before deleting a server or load balancer, cleanup records its attached FIPs.
Once the parent is gone, those FIPs can be released in the same run without another 24-hour wait.
If cleanup cannot identify a load balancer's FIPs, it still deletes the load balancer and the normal FIP age limit applies.
Volumes recorded before server deletion receive the same age exception once they detach and pass the volume checks.
When an unused port holds eligible FIPs, cleanup deletes the port first and then rechecks its FIPs.

The script retries server deletion and gives volumes time to detach.
Each run tracks its own retries and detached resources in memory.
After an interruption, the next run reads the current state from OpenStack.
Cleanup continues with other resources after an API failure.
A run with recorded errors exits with status 1.

### Floating IP reservations and CI teardown

The [CI destroy action](../actions/destroy/action.yml) releases the ingress and Zenith SSHD addresses recorded in `ci.env`.
It checks the project, address and environment description before deleting each allocation by ID.

Azimuth can reserve a FIP before Neutron shows an association.
Such a FIP can appear unused to scheduled cleanup and be released before provisioning starts.
Leafcloud does not support floating IP port forwarding, so cleanup skips that lookup.

## Evidence behind the rules

A review of 217 Leafcloud CI inventories from September to October 2026 found a volume marked `available` that Nova still referenced.
The `SSH` and `default` security groups also saw use after long idle periods.
The six- and 24-hour limits are CI policy.
The gaps between snapshots make it impossible to tell exactly when a resource became idle.

## Local tests

Run the tests against mocked OpenStack APIs.

```sh
python -m unittest discover -s tests -p 'test_cleanup_ci_resources.py'
```
