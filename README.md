# Disease Prediction GitOps

This repository manages the independent Oracle and Proxmox K3s clusters. Oracle runs the public
edge, frontends, backends, and platform interfaces. Proxmox runs the prediction services,
PostgreSQL, Vault, and Prometheus. Argo CD syncs the versioned Kubernetes resources.

## Before you start

- Use private Tailscale access and verify the Kubernetes context.
- Install the pinned tools in the [operations index](docs/operations/).
- Read [bootstrap](docs/bootstrap.md) before creating Argo CD or a root Application.
- Keep kubeconfigs and secret values out of Git. Oracle uses OCI Vault; Proxmox uses local Vault.
  Follow the [operations guides](docs/operations/) for changes.

## Quick start

For an existing cluster, inspect the context and render manifests from this repository root:

```bash
kubectl config current-context
kubectl get nodes
kubectl kustomize clusters/oracle
kubectl kustomize clusters/proxmox
```

Rendering does not apply the resources. Use the [documentation index](docs/) to select the correct
bootstrap or operations procedure before changing a cluster.

## Common commands

Run from this repository root with the intended context selected:

| Task                          | Command                              |
| ----------------------------- | ------------------------------------ |
| Inspect cluster nodes         | `kubectl get nodes`                  |
| Inspect Argo CD Applications  | `kubectl -n argocd get applications` |
| Render Oracle root manifests  | `kubectl kustomize clusters/oracle`  |
| Render Proxmox root manifests | `kubectl kustomize clusters/proxmox` |
| Preview Oracle root changes   | `kubectl diff -k clusters/oracle`    |

`kubectl diff` returns exit code 1 when it finds differences. Applications, charts, host manifests,
and Ansible have their own preview and change steps. The root Applications use self-healing with
pruning disabled. Removing a file from Git does not automatically remove its live resource.

## Documentation

- [GitOps guides](docs/): bootstrap, access, deployment, routes, secrets, monitoring, and recovery.
- [Oracle cluster](clusters/oracle/): root resources, components, bootstrap, and host automation.
- [Proxmox cluster](clusters/proxmox/): model services, data services, monitoring, and host
  automation.

## Related documentation

- [System architecture](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/tree/main/project/architecture).
- [Delivery overview](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/tree/main/project/delivery).
- [Infrastructure guides](https://github.com/Disease-Prediction-ASET26/disease-prediction-infra/tree/main/docs).
- [Contribution process](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/tree/main/project/contributing).
