# Assistant tool interface

Current status: under implementation. The target is a separate agent package that invokes typed
backend capabilities on behalf of an authenticated resident. The backend independently applies the
same authorization to structured commands and agent calls. The proposed lifecycle, event fields,
Google Sheets integration, idempotency limitations, deployment and tests are defined in
[the target design](../../../docs/plans/monorepo-target-design.md) and
[implementation plan](../../../docs/plans/monorepo-implementation-plan.md).

The user authorized runtime storage of Telegram identifiers and message text needed for
conversation and recovery. Real personal data and credentials must not be committed. Runtime
provider calls and external spreadsheet changes require separately configured credentials and
resources; implementing this feature is not authorization to operate them.
