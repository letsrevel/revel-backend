"""Social features seeding module - tags, follows."""

from django.contrib.contenttypes.models import ContentType

from common.models import Tag, TagAssignment
from events.management.commands.seeder.base import BaseSeeder
from events.models import Event, EventSeriesFollow, Organization, OrganizationFollow
from notifications.models import NotificationPreference

# Tag names
TAG_NAMES = [
    "Tech",
    "Music",
    "Art",
    "Food",
    "Sports",
    "Gaming",
    "Networking",
    "Workshop",
    "Conference",
    "Social",
    "Outdoor",
    "Virtual",
    "Family-Friendly",
    "21+",
    "Free",
    "Premium",
    "Community",
    "Professional",
    "Educational",
    "Entertainment",
]


class SocialSeeder(BaseSeeder):
    """Seeder for social features."""

    def seed(self) -> None:
        """Seed social features."""
        self._create_tags()
        self._create_tag_assignments()
        self._create_organization_follows()
        self._create_event_series_follows()

    def _create_tags(self) -> None:
        """Create reusable tags."""
        self.log("Creating tags...")

        # Check for existing tags
        existing_names = {name.lower() for name in Tag.objects.values_list("name", flat=True)}

        tags_to_create = [
            Tag(
                name=name,
                description=f"Events and organizations related to {name.lower()}",
                color=f"#{self.rand.randint(0, 0xFFFFFF):06x}",
            )
            for name in TAG_NAMES
            if name.lower() not in existing_names
        ]

        if tags_to_create:
            created = self.batch_create(Tag, tags_to_create, desc="Creating tags")
            self.log(f"  Created {len(created)} tags")

        # Only the seeder's own tags, so that a demo persona's tag does not land on random events (#1980).
        # The one shared name is "Conference": the seeder, the main dataset and a persona all use it.
        own_names = {name.lower() for name in TAG_NAMES}
        self.state.tags = [tag for tag in Tag.objects.all() if tag.name.lower() in own_names]
        self.log(f"  Using {len(self.state.tags)} tags")

    def _create_tag_assignments(self) -> None:
        """Assign tags to events and organizations."""
        self.log("Creating tag assignments...")

        if not self.state.tags:
            self.log("  No tags available, skipping")
            return

        assignments_to_create: list[TagAssignment] = []

        # Get content types
        event_ct = ContentType.objects.get_for_model(Event)
        org_ct = ContentType.objects.get_for_model(Organization)

        # Tag ~60% of events with 1-4 tags each
        events_to_tag = self.random_sample(self.state.events, int(len(self.state.events) * 0.6))

        for event in events_to_tag:
            num_tags = self.random_int(1, 4)
            event_tags = self.random_sample(self.state.tags, num_tags)

            for tag in event_tags:
                assignments_to_create.append(
                    TagAssignment(
                        tag=tag,
                        content_type=event_ct,
                        object_id=event.id,
                    )
                )

        # Tag ~80% of organizations with 2-5 tags each
        orgs_to_tag = self.random_sample(self.state.organizations, int(len(self.state.organizations) * 0.8))

        for org in orgs_to_tag:
            num_tags = self.random_int(2, 5)
            org_tags = self.random_sample(self.state.tags, num_tags)

            for tag in org_tags:
                assignments_to_create.append(
                    TagAssignment(
                        tag=tag,
                        content_type=org_ct,
                        object_id=org.id,
                    )
                )

        # Use ignore_conflicts to handle potential duplicates
        TagAssignment.objects.bulk_create(assignments_to_create, ignore_conflicts=True)
        self.log(f"  Created tag assignments (up to {len(assignments_to_create)})")

    def _create_organization_follows(self) -> None:
        """Create organization follows."""
        self.log("Creating organization follows...")

        follows_to_create: list[OrganizationFollow] = []
        announcement_opt_outs: list[OrganizationFollow] = []
        user_org_pairs: set[tuple[str, str]] = set()

        for org in self.state.organizations:
            # 10-50 followers per org
            num_followers = self.random_int(10, 50)
            available_users = [u for u in self.state.users if (str(u.id), str(org.id)) not in user_org_pairs]

            if not available_users:
                continue

            followers = self.random_sample(available_users, min(num_followers, len(available_users)))

            for user in followers:
                user_org_pairs.add((str(user.id), str(org.id)))
                opts_out_of_announcements = not self.random_bool(0.6)

                follow = OrganizationFollow(
                    user=user,
                    organization=org,
                    notify_new_events=self.random_bool(0.7),
                    is_public=self.random_bool(0.5),
                    is_archived=self.random_bool(0.1),
                )
                follows_to_create.append(follow)
                if opts_out_of_announcements and not follow.is_archived:
                    announcement_opt_outs.append(follow)

        self.batch_create(OrganizationFollow, follows_to_create, desc="Creating org follows")
        self._mute_announcement_opt_outs(announcement_opt_outs)
        self.log(f"  Created {len(follows_to_create)} organization follows")

    def _mute_announcement_opt_outs(self, opted_out: list[OrganizationFollow]) -> None:
        """Seed the per-org mute for active follows opting out of announcements (#1031)."""
        if not opted_out:
            return
        prefs_by_user = dict(
            NotificationPreference.objects.filter(user_id__in={f.user_id for f in opted_out}).values_list(
                "user_id", "id"
            )
        )
        through = NotificationPreference.muted_organizations.through
        through.objects.bulk_create(
            [
                through(notificationpreference_id=prefs_by_user[f.user_id], organization_id=f.organization_id)
                for f in opted_out
                if f.user_id in prefs_by_user
            ],
            ignore_conflicts=True,
        )

    def _create_event_series_follows(self) -> None:
        """Create event series follows."""
        self.log("Creating event series follows...")

        follows_to_create: list[EventSeriesFollow] = []
        user_series_pairs: set[tuple[str, str]] = set()

        for series in self.state.event_series:
            # 5-25 followers per series
            num_followers = self.random_int(5, 25)
            available_users = [u for u in self.state.users if (str(u.id), str(series.id)) not in user_series_pairs]

            if not available_users:
                continue

            followers = self.random_sample(available_users, min(num_followers, len(available_users)))

            for user in followers:
                user_series_pairs.add((str(user.id), str(series.id)))

                follows_to_create.append(
                    EventSeriesFollow(
                        user=user,
                        event_series=series,
                        notify_new_events=self.random_bool(0.8),
                        is_public=self.random_bool(0.5),
                        is_archived=self.random_bool(0.05),
                    )
                )

        self.batch_create(EventSeriesFollow, follows_to_create, desc="Creating series follows")
        self.log(f"  Created {len(follows_to_create)} event series follows")
