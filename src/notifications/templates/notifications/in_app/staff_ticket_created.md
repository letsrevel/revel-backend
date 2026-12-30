{% load i18n %}{% blocktranslate with holder=context.ticket_holder_name event=context.event_name %}**{{ holder }}** has registered for **{{ event }}**.{% endblocktranslate %}

**{% trans "Ticket Details:" %}**
- {% trans "Holder:" %} {{ context.ticket_holder_name }} ({{ context.ticket_holder_email }})
- {% trans "Tier:" %} {{ context.tier_name }}{% if context.group_size %}
- {% blocktranslate with size=context.group_size %}Group ticket for {{ size }} people{% endblocktranslate %}{% if context.group_member_names %}
- {% trans "Other people:" %} {{ context.group_member_names|join:", " }}{% endif %}{% endif %}
- {% trans "Status:" %} {{ context.ticket_status }}
- {% trans "Ticket ID:" %} `{{ context.ticket_id }}`{% if context.ticket_note %}
- {% trans "Note:" %} {{ context.ticket_note }}{% endif %}

[{% trans "View Event" %}]({{ context.event_url }})
