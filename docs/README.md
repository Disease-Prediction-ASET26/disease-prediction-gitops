# GitOps guides

Run commands from this repository root unless a guide gives another location. Check the cluster
context before each change.

| Task                                                                    | Start here                                                                                                                  |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Bootstrap Oracle Argo CD                                                | [Oracle bootstrap](bootstrap.md)                                                                                            |
| Find an access, deployment, identity, monitoring, or recovery procedure | [Operations index](operations/)                                                                                             |
| Understand service placement and trust boundaries                       | [Project architecture](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/tree/main/project/architecture) |
| Understand delivery across repositories                                 | [Delivery overview](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/tree/main/project/delivery)        |
| Change Oracle cloud resources                                           | [Infrastructure guides](https://github.com/Disease-Prediction-ASET26/disease-prediction-infra/tree/main/docs)               |

The [cluster folders](../clusters/) define managed resources. Bootstrap files, host manifests, and
Ansible playbooks have separate application steps. Use the owning runbook for preview, apply,
modification, rollback, and removal.
