# Revel with an AI assistant (MCP)

!!! warning "No personal data goes through Revel's MCP server"

    The MCP server never returns or acts on information about people: attendees, ticket holders, RSVPs,
    invitations, members, staff, check-ins, or questionnaire answers and evaluations.

    So some things you can do in Revel itself cannot be done from an AI assistant. For example, you cannot see
    who is coming or review applications. That is on purpose. It is the price we pay to stay true to our privacy
    values and our [privacy policy](https://letsrevel.io/legal/privacy). Do those tasks in Revel.

    Aggregates are fine. For example, a tool can return a count, such as the number of people an announcement
    would reach. You can also send an announcement to a group. The assistant never sees who is in the group.

This guide is for organizers. It explains how to connect an AI assistant to your Revel organization and what the
assistant can do for you.

## What MCP is

The Model Context Protocol (MCP) is an open standard. It lets an AI assistant, such as Claude, call tools in
another service. Revel runs an MCP server. When you connect it, the assistant can set up and manage your events
for you. You describe what you want in plain words, and the assistant calls Revel's tools.

The assistant acts as you. It can only do what your role in the organization allows, and only within the
permissions you approve when you connect it.

## Connect Claude

1. In Claude, add a **custom connector**.
2. Enter this URL: `https://api.letsrevel.io/mcp`.
3. Claude sends you to Revel. Log in and read the consent screen.
4. Approve the permissions (called *scopes*) that you want to give the assistant. The assistant can use a tool
   only if you gave it the scope that the tool needs. The scopes that matter for organizers are
   `org:read`, `org:settings`, `org:events`, `org:tickets`, `org:members`, `org:announcements`,
   `org:potluck` and `org:questionnaires`. To bring a dish to an event you attend, approve `me:potluck`.
   If you connected before this scope existed, remove the connection and connect again to get it.

To remove access, open *Settings → Connected apps* in Revel and remove the app. This deletes its tokens
immediately.

Other MCP hosts work the same way. For the technical flow, see
[Connecting an MCP host](../developer-guide/oauth.md#connecting-an-mcp-host).

## What you can do

The server offers more than 120 tools. Most tools are in these areas:

| Area | What the assistant can do |
|------|---------------------------|
| Organizations | List your organizations, event series and tags. |
| Events | Search public events. List and read your events. Create a draft, edit it, change the schedule and the slug, duplicate it, add tags, publish, unpublish, close or cancel it. Preview the refunds of a cancellation. Read and change the waitlist settings. |
| Event series | Create series and recurring series. Edit the template and the recurrence. Pause, resume, generate or cancel occurrences. Check drift from the template. |
| Tickets | Manage ticket tiers, series passes and discount codes. Block or release seats. |
| Questionnaires | Build questionnaires: sections, questions and answer options. Duplicate them, set their status, assign them to events or series, or set the full list of events or series of a questionnaire. When you set the event list, links to recurring-series templates stay, so future occurrences keep the questionnaire. When you set the series list, every series that you leave out is removed. |
| Organization settings | Edit the profile, the branding and the tags. Preview a brand theme. Manage venues, sectors, seats and price categories. List, create and edit organization resources. Created resources are links or texts; files cannot be uploaded. |
| Membership | Manage membership tiers and plans. |
| Public information | Read what any visitor sees without signing in: an event by its slugs, the public calendar, ticket tiers, seating charts and free seats, public event series and passes, an organization's public profile, membership tiers, plans and resources, and the cities and countries list. |
| Access rules | Explain, topic by topic, who can see an event, RSVP or get a ticket. The text is the same as on [Access Rules](access-rules.md). It is general: it does not say whether a certain person can attend. |
| Finance totals | Read event revenue, ticket sales by source (campaign tags) and membership subscription metrics. These are counts and sums only. |
| Announcements | Write announcement drafts and check how many people they would reach. Send, schedule or unschedule them. |
| Potluck | List the potluck items of an event. Add an item (previewed first; eligible people get a notification while the potluck is open; it starts unclaimed), change an item (no notification is sent) or delete one (eligible people at the event get a notification, unless they turned notifications off). As an attendee (`me:potluck`, with an attending ticket or a YES RSVP): list the items, add an item and claim it for yourself (the potluck must be open), claim an item, or release an item you hold. Each of these writes is previewed first and notifies eligible people. A claim is always for you, never for another person, and it works while the potluck is closed, as in the app. |
| Deletes | Delete an event or an event series (refused when it has a sold, checked-in or cancelled ticket), a ticket tier, series pass, discount code, announcement, venue (with sectors, seats and price categories), membership tier or plan, resource, questionnaire or a part of one, or a potluck item. Clear tags, remove logos and cover images, and unassign a questionnaire from an event or series. Each delete is previewed first. |

Setup order for a new event: create the event (it starts as a draft), add ticket tiers, add questionnaires, and
publish last. Publishing makes the event visible and open for purchase.

## You approve what has an effect on other people

Some actions reach other people, make something public, or open sales. For these actions, the assistant first
gets a **preview**. The preview says what will happen, and nothing changes. The assistant shows you the preview.
It repeats the action with `confirm: true` only after you agree.

Every delete is in this group. The preview shows what goes away, and some deletes are refused when people already hold tickets or answers.

Examples: publishing, cancelling or closing an event, deleting a venue or a ticket tier, creating a ticket tier that goes on sale, creating or
changing a membership plan or series pass, and sending or scheduling an announcement.

## What is not available

- **Information about people.** See the notice at the top of this page.
- **Questionnaire answers and evaluations.** The assistant can build questionnaires. It cannot read the
  submissions or evaluate them.
- **Payouts and billing.** Payment accounts, invoices and billing identity are not available.
- **Ownership transfer.**
- **Webhooks and tokens.**

Do these tasks in Revel itself.

## Troubleshooting

- **The assistant says a tool is not allowed.** The connection does not have the scope that the tool needs.
  Remove the connection in *Settings → Connected apps* and connect again. Approve the scope on the consent
  screen.
- **The assistant says you lack permission.** Your role in the organization does not allow the action. Ask an
  organization owner.
- **A hosted client gets `403` from `/mcp`.** The server refuses requests whose `Origin` is not allowed. The
  operator of the Revel instance must add the origin to `CORS_ALLOWED_ORIGINS`. See
  [Connecting an MCP host](../developer-guide/oauth.md#connecting-an-mcp-host).
- **`/mcp` answers `404`.** The operator turned the MCP server off, or the instance has no OAuth provider.
