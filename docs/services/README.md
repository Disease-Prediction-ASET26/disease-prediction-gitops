# Service operations

Use these guides to deploy, configure, back up, and recover the services. The same application
procedure covers development and production; each step identifies its environment.

| Task                                                            | Guide                                       |
| --------------------------------------------------------------- | ------------------------------------------- |
| Deploy or roll back frontend, backend, and prediction workloads | [Application stacks](disease-prediction.md) |
| Configure application sign-in or operate Hanko                  | [Hanko](hanko.md)                           |
| Expire old development sign-in flows                            | [Hanko flow expiry](hanko-flow-expiry.md)   |
| Operate PostgreSQL and local Vault on Proxmox                   | [Data services](proxmox-data-services.md)   |
| Create and verify a development or production database backup   | [Database backups](database-backup.md)      |

For routes, access, and Oracle secrets, use [cluster platform](../platform/). For dashboards and
telemetry failures, use [observability](../observability/).
