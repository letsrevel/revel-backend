# Permissions & Roles

Revel implements a layered permission system built on three distinct concepts: **organization ownership**, **staff memberships with granular permissions**, and **member memberships with statuses**. Permissions are enforced at the API layer via Django Ninja Extra permission classes that use the `has_object_permission` pattern.

!!! info "Admin panel groups are separate"
    This page covers **API-layer** permissions only. The Django admin panel
    (`/admin/`) uses Django's built-in `auth.Group` system, which is independent
    of `OrganizationStaff.permissions`. See the
    [Admin groups runbook](../runbooks/admin-groups.md) for the `Sales` group
    policy and the `sync_sales_group` management command.

## Permission Hierarchy

```mermaid
flowchart TD
    subgraph Auth["Authentication Layer"]
        JWT["I18nJWTAuth<br/>(required)"]
        OptAuth["OptionalAuth<br/>(anonymous allowed)"]
    end

    subgraph OrgRoles["Organization Roles (3 separate concepts)"]
        Owner["Organization.owner<br/><i>FK to RevelUser</i><br/>Full control, implicit all permissions"]
        Staff["OrganizationStaff<br/><i>through model</i><br/>JSON permissions field"]
        Member["OrganizationMember<br/><i>through model</i><br/>status + tier"]
    end

    subgraph PermClasses["Permission Classes (RootPermission subclasses)"]
        OrgPerm["OrganizationPermission(action)"]
        EventPerm["EventPermission(action)"]
        SeriesPerm["EventSeriesPermission(action)"]
        QuestPerm["QuestionnairePermission(action)"]
        OwnerOnly["IsOrganizationOwner()"]
        StaffOnly["IsOrganizationStaff()"]
        TicketPerm["CanPurchaseTicket()"]
    end

    subgraph Resolution["Permission Resolution"]
        CheckOwner{"Is user the<br/>Organization.owner?"}
        CheckStaff{"Is user in<br/>OrganizationStaff?"}
        CheckPerm{"staff.has_permission<br/>(action, event_id)?"}
        Granted["Granted"]
        Denied["Denied (403)"]
    end

    JWT --> PermClasses
    OptAuth -->|"no permission classes"| Granted

    OrgPerm --> CheckOwner
    EventPerm --> CheckOwner
    SeriesPerm --> CheckOwner
    QuestPerm --> CheckOwner

    CheckOwner -->|"Yes"| Granted
    CheckOwner -->|"No"| CheckStaff
    CheckStaff -->|"Yes"| CheckPerm
    CheckStaff -->|"No"| Denied
    CheckPerm -->|"True"| Granted
    CheckPerm -->|"False"| Denied
```

## Organization Roles

Revel does **not** use a single `role` field. Instead, a user's relationship with an organization is determined by three independent models:

### 1. Organization Owner (`Organization.owner`)

A direct `ForeignKey` from `Organization` to `RevelUser`. There is exactly one owner per organization.

```python
class Organization(TimeStampedModel, ...):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_organizations",
    )
```

!!! info "Owner privileges"
    The owner **implicitly bypasses the organization permission checks**: `has_org_permission` returns `True` for `organization.owner_id == request.user.id` before looking at staff permissions. The OAuth scope gate (`scope_allows`, see below) runs **before** that, so an owner calling through an app token is still limited to the token's scopes.

### 2. Organization Staff (`OrganizationStaff`)

A **through model** for the `Organization.staff_members` M2M field. Each staff record carries a JSON `permissions` field validated by `PermissionsSchema`.

```python
class OrganizationStaff(TimeStampedModel):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    permissions = models.JSONField(
        default=_get_default_permissions,
        validators=[_validate_permissions],
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"],
                name="unique_organization_staff",
            )
        ]
```

### 3. Organization Member (`OrganizationMember`)

A **through model** for the `Organization.members` M2M field. Members have a `status` and an optional `tier`.

```python
class OrganizationMember(TimeStampedModel):
    class MembershipStatus(models.TextChoices):
        ACTIVE = "active"
        PAUSED = "paused"
        CANCELLED = "cancelled"
        BANNED = "banned"

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    status = models.CharField(
        default=MembershipStatus.ACTIVE,
        choices=MembershipStatus.choices,
    )
    tier = models.ForeignKey(MembershipTier, on_delete=models.SET_NULL, null=True)
```

| Status | Visibility | Ticket Purchase | Notes |
|---|---|---|---|
| **ACTIVE** | Can see members-only orgs | Yes (if tier matches) | Full membership |
| **PAUSED** | Can see members-only orgs | Depends on context | Temporarily inactive |
| **CANCELLED** | Treated as no membership | No | As if the record doesn't exist |
| **BANNED** | Cannot see **any** orgs (even public) | No | Total exclusion; also ends the staff role |
| **AWAITING_PAYMENT** | Treated as no membership | No | Holds a slot until the first offline payment; grants nothing |

!!! note "Only ACTIVE is a member for purchases and exemptions"
    CANCELLED and AWAITING_PAYMENT records give no member privileges. Day memberships (temporary tiers, granted by tickets) are register-only records, never `OrganizationMember` rows, so they grant no member privileges either; see [Member register](member-register.md).

!!! warning "Members have no management permissions"
    `OrganizationMember` does **not** carry any permission flags. Members cannot manage events, tickets, or organization settings. Membership only controls **visibility** and **ticket purchase eligibility**.

## Staff Permissions (`PermissionMap` and `PermissionsSchema`)

Staff permissions are stored as structured JSON on `OrganizationStaff.permissions`, validated by the Pydantic types defined in `events/models/organization.py`:

### `PermissionMap`

A flat set of boolean flags representing individual actions:

| Permission | Default | Description |
|---|---|---|
| `view_organization_details` | `True` | See the organization's financial identity (VAT id, tax number, billing name, address and email, Stripe account id and email) in the organization admin detail. Without it these fields come back empty (`""`) or `null`, and a returned form cannot change them |
| `create_event` | `False` | Create new events |
| `create_event_series` | `False` | Create event series |
| `edit_event_series` | `False` | Edit event series |
| `delete_event_series` | `False` | Delete event series |
| `edit_event` | `True` | Edit existing events |
| `delete_event` | `False` | Delete events |
| `open_event` | `True` | Open an event for registration |
| `manage_tickets` | `True` | Manage ticket tiers and settings |
| `close_event` | `True` | Close event registration |
| `manage_event` | `True` | General event management |
| `check_in_attendees` | `True` | Check in ticket holders (staff with only this flag see the private organizer note, read-only, in scan responses) |
| `invite_to_event` | `True` | Send event invitations |
| `edit_organization` | `False` | Edit organization settings |
| `manage_members` | `False` | Manage members and membership requests; also gates private organizer notes, the phone numbers in every staff view (members, staff, tickets, series pass holders) and exact-email user lookup |
| `manage_potluck` | `False` | Manage potluck items |
| `create_questionnaire` | `False` | Create questionnaires |
| `edit_questionnaire` | `False` | Edit questionnaires |
| `delete_questionnaire` | `False` | Delete questionnaires |
| `evaluate_questionnaire` | `True` | Review and score questionnaire submissions |
| `send_announcements` | `False` | Send announcements to members |
| `manage_subscriptions` | `True` | Manage membership subscriptions |
| `manage_polls` | `False` | Manage organization polls |
| `manage_webhooks` | `False` | Manage organization webhook destinations (session-only, no OAuth scope) |

Cancelling an event also cancels its unpaid reservations. This needs only the permission for the cancel: `manage_event`
for an event (`update_event_status`), and `edit_event_series` for one event of a recurring series
(`cancel_series_occurrence`). `manage_tickets` is required only when the cancel also refunds the paid tickets
(`refund_tickets=true`). An online payment that arrives after the release is refunded automatically.

### `PermissionsSchema` (with per-event overrides)

Wraps `PermissionMap` with support for **per-event overrides**:

```python
class PermissionsSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default: PermissionMap = Field(default_factory=PermissionMap)
    # The keys dump as strings in every mode, so a response can encode them.
    event_overrides: dict[t.Annotated[uuid.UUID, PlainSerializer(str)], EventPermissionOverrides] = Field(
        default_factory=dict
    )
```

When the owner saves the permissions of a staff member, an omitted `default` or `event_overrides` keeps the stored value.
A value that the request sends, also `{}`, replaces the stored value.
In a `default` that the request sends, an omitted right takes its schema default.

`EventPermissionOverrides` is a `TypedDict` with the same rights as `PermissionMap`, all optional and without a default.
A right that an override leaves out stays absent in the stored JSON and in every response (#2137).
Overrides that the API saved before #2137 name every right, so `default` does not change them.
An override that was stored with only some rights (for example, typed in the Django admin) follows `default` for the others.
Before #2137, those rights were denied.

The JSON stored on `OrganizationStaff.permissions` looks like:

```json
{
  "default": {
    "create_event": false,
    "edit_event": true,
    "check_in_attendees": true,
    ...
  },
  "event_overrides": {
    "550e8400-e29b-41d4-a716-446655440000": {
      "edit_event": false,
      "check_in_attendees": true
    }
  }
}
```

!!! tip "Per-event override resolution"
    When checking a permission, `OrganizationStaff.has_permission(permission, event_id)` first looks in `event_overrides[event_id]`. A permission that this map names, true or false, wins for the event. Any other permission follows `default`. The keys are event ids as strings; `Organization.has_org_permission(user_id, action, event_id)` takes a `UUID` and converts it.

    ```python
    def has_permission(self, permission: str, event_id: str | None = None) -> bool:
        if event_id:
            override = self.permissions.get("event_overrides", {}).get(event_id, {})
            if permission in override:
                return bool(override[permission])
        return bool(self.permissions.get("default", {}).get(permission, False))
    ```

### Staff notification recipients

Staff notifications use the same permission map (`NOTIFICATION_REQUIRED_PERMISSIONS` in
`notifications/service/eligibility.py`). The owner always receives them. A staff member receives a
notification only when they hold its required permission:

- For a notification about one event (tickets, refunds, RSVPs, invitation requests, questionnaire
  submissions for an event), the effective permission for that event decides, by the
  `has_permission(permission, event_id)` rule above. An override can remove a staff member or add one.
- For a notification about several events (an unmatched or failed refund, or a dispute, on a series-pass charge), the staff
  member needs the permission on every one of them.
- The skipped-fiscal-document digest is filtered per staff member: it lists only the documents of
  events where their effective `manage_tickets` is on. A document covers the events of all its
  payments and its stored event, and the staff member needs the permission on each. The owner gets every document.
- For an organization-wide notification, the `default` map decides.
- RSVP notifications need `invite_to_event`. Follower notifications need `manage_members`.
- Series pass purchase and cancellation notices go to staff who hold `manage_tickets` on every
  event the pass covers (`SeriesPass.covered_tier_links()`: a cancelled event is not covered, #1918).
  A pass that covers no event follows the `default` map.

### Where event overrides apply

The effective permission for the event (override first, then `default`; the owner is always allowed)
decides on every path that acts on one event (#1917):

- The event-admin routes: `EventPermission` and `ManagePotluckPermission` pass the event id, and so do
  the inline checks (the refund on cancel, the private note on a ticket).
- `PollPermission` for a poll of an event. A poll of the organization uses the `default` map. Creating a
  poll on an event, or moving a poll to another event or to the organization, also needs `manage_polls`
  for the target (`require_manage_polls_on_target_event`).
- Announcements to one event's attendees. The announcement routes are gated by the `default` map; every
  write to an announcement that targets one event (create, update, send, schedule, unschedule, delete) also
  needs `send_announcements` for that event (`require_permission_on_event`), on the current and on the new
  target. The read routes (list, detail, recipient count) use the `default` map.
- The Telegram Accept and Reject buttons of an invitation request.

Actions on the organization or a series use the `default` map: `OrganizationPermission`,
`EventSeriesPermission`, `QuestionnairePermission`, the series pass links, and `CanDuplicateEvent`
(a duplicate is a new event, so it needs `create_event` on the organization).

On routes gated by the `default` map (poll create, announcements), the event check is added on top: a
staff member needs the permission in the `default` map and for the event. An override that grants it
only for the event does not open these routes.

## Permission Classes

All permission classes live in `events/controllers/permissions.py` and inherit from `RootPermission`, which itself extends Django Ninja Extra's `BasePermission`. The classes that resolve a `PermissionMap` flag (`EventSeriesPermission`, `EventPermission`, `OrganizationPermission`, `QuestionnairePermission`) share an intermediate base, `PermissionMapPermission`, which types `action` as `PermissionKey` so mypy rejects an unknown flag name.

### `RootPermission` (base class)

```python
class RootPermission(BasePermission):
    def __init__(self, action: str) -> None:
        self.action = action

    def has_permission(self, request, controller) -> bool:
        return True  # Always passes; actual check is in has_object_permission
```

!!! note "Why `has_permission` always returns `True`"
    Django Ninja Extra calls `has_permission` first (request-level), then `has_object_permission` (object-level). The actual authorization logic lives entirely in `has_object_permission`, which receives the resolved object from `get_object_or_exception`.

### Permission Class Reference

| Class | `action` parameter | Object type | Description |
|---|---|---|---|
| `OrganizationPermission(action)` | Any `PermissionMap` field | `Organization` | Checks owner or staff permission on the org |
| `EventPermission(action)` | Any `PermissionMap` field | `Event` | Checks owner or staff permission via `event.organization` |
| `EventSeriesPermission(action)` | Any `PermissionMap` field | `EventSeries` | Checks owner or staff permission via `series.organization` |
| `QuestionnairePermission(action)` | Any `PermissionMap` field | `OrganizationQuestionnaire` | Delegates to `OrganizationPermission` via `questionnaire.organization` |
| `IsOrganizationOwner()` | `"is_owner"` (ignored) | `Organization` | Owner-only; raises `PermissionDenied` for non-owners |
| `IsOrganizationStaff()` | `"is_staff"` (ignored) | `Organization` | Owner **or** any staff member (no specific permission needed) |
| `CanDuplicateEvent()` | `"create_event"` | `Event` | Checks `create_event` via the event's organization |
| `ManagePotluckPermission()` | `"manage_potluck"` | `PotluckItem` | Item creator, org owner, or staff with `manage_potluck` |
| `PotluckItemPermission(action)` | Configurable | `Event` | Owner, staff, or attendee (with special `potluck_open` check) |
| `AttendeePotluckPermission(action)` | Configurable | `Event` | Attendee rules only, for the `me:potluck` `attendee-*` routes: an attending ticket or YES RSVP (owner/staff count as entitled), and create needs `potluck_open` for everyone (#1911) |
| `CanPurchaseTicket()` | `"can_purchase"` | `TicketTier` | Checks pause, sale window + `purchasable_by` eligibility |

### Common Permission Check Pattern

Every action-based permission class follows the same two steps: the OAuth scope gate, then the organization's permission check:

```python
class OrganizationPermission(PermissionMapPermission):
    def has_object_permission(self, request, controller, obj: Organization) -> bool:
        # 1. App tokens must hold a scope that unlocks this action (no-op for sessions)
        scope_allows(request, self.action)
        # 2. Owner passes; staff pass if the flag is set; everyone else is denied
        return obj.has_org_permission(request.user.id, self.action)
```

!!! info "OAuth scope ceiling"
    `scope_allows` runs before any owner short-circuit, so an organization owner holding a narrowly scoped app token cannot exceed its scopes. An app token's effective power is its granted scopes intersected with the user's current organization permissions. See the [OAuth developer guide](../developer-guide/oauth.md).

## Usage in Controllers

Permissions are wired to endpoints via the `permissions=` parameter on either the `@api_controller` decorator (class-level default) or individual `@route.*` decorators (per-endpoint override).

### Class-Level Permissions

When all endpoints in a controller share the same permission, set it at the class level:

```python
@api_controller(
    "/event-series-admin/{series_id}",
    auth=I18nJWTAuth(),
    permissions=[EventSeriesPermission("edit_event_series")],
    tags=["Event Series Admin"],
    throttle=WriteThrottle(),
)
class EventSeriesAdminController(UserAwareController): ...
```

### Per-Endpoint Permissions

Override permissions on specific endpoints when they require different access levels:

```python
@api_controller(
    "/organization-admin/{slug}",
    auth=I18nJWTAuth(),
    tags=["Organization Admin"],
    throttle=WriteThrottle(),
)
class OrganizationAdminCoreController(OrganizationAdminBaseController):
    @route.get(
        "",
        permissions=[IsOrganizationStaff()],  # Any staff can view
        throttle=UserDefaultThrottle(),
    )
    def get_organization(self, slug: str) -> models.Organization:
        return self.get_one(slug)

    @route.put(
        "",
        permissions=[OrganizationPermission("edit_organization")],  # Needs specific permission
    )
    def update_organization(self, slug: str, payload: schema.OrganizationEditSchema):
        organization = self.get_one(slug)
        return update_db_instance(organization, payload)

    @route.post(
        "/stripe/connect",
        permissions=[IsOrganizationOwner()],  # Owner only
    )
    def stripe_connect(self, slug: str, payload: EmailSchema): ...
```

!!! warning "Owner-only fields inside `edit_organization`-gated endpoints"
    A few financially sensitive organization fields are **owner-only even when the
    endpoint itself is gated by `edit_organization`** (which is staff-grantable). The
    update flows past the permission class, but the service layer re-checks ownership
    and rejects the change for non-owners.

    The current example is `revenue_report_cadence` (it controls scheduled financial-report
    delivery, consistent with the owner-only org revenue endpoints). A non-owner staff
    member with `edit_organization` can update other org fields, but attempting to change
    `revenue_report_cadence` raises `RevenueReportCadenceOwnerOnlyError`. The check lives in
    `update_organization` (`events/service/organization_service.py`), not in the permission
    class (carve-out introduced in v1.65.0).

!!! warning "Owner-only blacklist entries inside the `manage_members`-gated blacklist"
    The blacklist has a similar carve-out. Staff with `manage_members` can add blacklist
    entries, but only the owner can add an entry that matches a current staff member (by
    account, email, phone or telegram). Other staff get 403. An owner-created entry also
    removes the staff role, like `DELETE /staff/{user_id}`. The check lives in
    `add_to_blacklist` (`events/service/blacklist_service.py`).

    In the other direction, a person who is on the organization's blacklist cannot be made
    staff: `add_staff` (`events/service/organization_service/membership.py`) answers 400.
    Claiming a staff-granting token refuses a blacklisted person too.

### How `get_object_or_exception` Triggers Permission Checks

The `get_object_or_exception` method (inherited from `ControllerBase`) fetches the object from the queryset and then calls `check_object_permissions` against the controller's permission classes. This is why permission classes receive the resolved object in `has_object_permission`.

```python
class EventAdminBaseController(UserAwareController):
    def get_queryset(self) -> QuerySet[models.Event]:
        return models.Event.objects.for_user(self.user(), include_past=True)

    def get_one(self, event_id: UUID) -> models.Event:
        # Fetches object AND runs has_object_permission for all permission classes
        return t.cast(
            models.Event,
            self.get_object_or_exception(self.get_queryset(), pk=event_id),
        )
```

```mermaid
sequenceDiagram
    actor User
    participant Controller
    participant Auth as I18nJWTAuth
    participant QS as get_queryset()
    participant Perm as has_object_permission()

    User->>Controller: Request with JWT
    Controller->>Auth: Validate token
    Auth-->>Controller: RevelUser

    Controller->>QS: get_object_or_exception(qs, pk=id)
    QS-->>Controller: Object (or 404)

    Controller->>Perm: check_object_permissions(object)

    alt Organization.owner
        Perm-->>Controller: True (immediate)
    else OrganizationStaff with permission
        Perm-->>Controller: staff.has_permission(action) -> True
    else OrganizationStaff without permission
        Perm-->>Controller: False -> PermissionDenied (403)
    else Not staff
        Perm-->>Controller: False -> PermissionDenied (403)
    end

    Controller->>Controller: Execute endpoint logic
    Controller-->>User: Response
```

## Authentication

### `I18nJWTAuth`

The default authentication class. Requires a valid JWT access token in the `Authorization` header. Activates the authenticated user's preferred language for the request.

```python
@api_controller("/events", auth=I18nJWTAuth(), throttle=UserDefaultThrottle())
class EventAdminController(UserAwareController): ...
```

### `OptionalAuth`

Extends `I18nJWTAuth` for endpoints that work with or without authentication. If no token is present, sets `request.user` to `AnonymousUser` and continues.

```python
@api_controller("/event-series", auth=OptionalAuth(), tags=["Event Series"])
class EventSeriesController(UserAwareController):
    def list_event_series(self, ...):
        # self.maybe_user() returns RevelUser or AnonymousUser
        ...
```

!!! warning "Use `maybe_user()` with `OptionalAuth`"
    When using `OptionalAuth`, call `self.maybe_user()` (returns `RevelUser | AnonymousUser`) instead of `self.user()` (which casts to `RevelUser` unconditionally). Both are defined on `UserAwareController`.

## Ticket Purchase Eligibility

`CanPurchaseTicket` is a specialized permission class that checks both the **sale window** and **audience restrictions** on a `TicketTier`:

| `TicketTier.PurchasableBy` | Who can purchase |
|---|---|
| `PUBLIC` | Anyone |
| `MEMBERS` | Organization members only |
| `INVITED` | Event invitees only |
| `INVITED_AND_MEMBERS` | Members or invitees |
| `NON_MEMBERS` | Everyone except members (optionally only members of `excluded_membership_tiers`) |

The check order is: `sales_paused` -> sale window -> `PUBLIC` -> org owner/staff -> the `NON_MEMBERS` branch (`is_member_excluded`) -> member eligibility -> invitation check (which honours `restrict_purchase_to_linked_invitations`, so an invitation must then be linked to the tier).

A `NON_MEMBERS` tier with no `excluded_membership_tiers` shuts out every eligible member; with some, only members of those tiers.

### Membership predicates

Membership-status semantics live in `events/utils/membership_access.py`, so no call site hand-rolls a `status` filter:

- `eligible_memberships()`: **ACTIVE only**. May act as a member (buy member tiers, exemptions, member comms).
- `visible_memberships()`: ACTIVE and PAUSED. May see member-only content.
- `awaiting_payment_memberships()`: AWAITING_PAYMENT, held until the first offline payment.
- `banned_memberships()`: BANNED.

`test_membership_access_guard.py` is an AST walk that fails when new code re-introduces an inline membership status filter or comparison outside its allowlists.

## Organization Visibility

Organizations use a `Visibility` enum (from `VisibilityMixin`) that controls who can discover them:

| Visibility | Who can see |
|---|---|
| `PUBLIC` | Everyone (except banned/blacklisted users) |
| `UNLISTED` | Everyone with the link; hidden from discovery lists for non-staff |
| `MEMBERS_ONLY` | Active/paused members, staff, and owner |
| `STAFF_ONLY` | Staff and owner only (an organization created through the API starts here) |

`PRIVATE` is not an organization visibility (#1882). The model choices and the API reject it. For an organization it
meant the same as `MEMBERS_ONLY`, and migration `0173` moved the existing private organizations there.

### Live events set a minimum (#1882)

An organization is never less visible than its live events need. "Live" means OPEN or CLOSED, not a template and not
ended. The rule is in `events/service/org_visibility.py`.

| Event visibility | Minimum organization visibility |
|---|---|
| `public`, `unlisted`, `private` (invite) | `unlisted` |
| `members-only` | `members-only` |
| `staff-only` | none |

- A request that makes an event need more (publish, create live, widen or reschedule a live event, auto-publishing
  series generation, template visibility propagation) returns 409 `org_visibility_too_low` when the organization is
  below the minimum. The same request with `org_visibility` (one of `allowed`) raises the organization in the same
  transaction. A change that does not raise the requirement is never checked.
- Lowering the organization below what its live, not-yet-ended events need returns 409
  `org_visibility_below_live_events` (API and admin form).
- The daily series generation has nobody to ask: it creates the occurrences as drafts and logs
  `series_auto_publish_blocked_by_org_visibility`.

!!! info "See also"
    The [Eligibility Pipeline](eligibility-pipeline.md) documents how event-level access controls (questionnaires, max attendees, RSVP deadlines) are evaluated in sequence.
