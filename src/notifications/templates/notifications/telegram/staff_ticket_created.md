{% load i18n %}{% blocktranslate with holder=context.ticket_holder_name event=context.event_name %}<b>{{ holder }}</b> has registered for <b>{{ event }}</b>.{% endblocktranslate %}

<b>{% trans "Ticket Details:" %}</b>
• {% trans "Holder:" %} {{ context.ticket_holder_name }}
• {% trans "Tier:" %} {{ context.tier_name }}{% if context.group_size %}
• {% blocktranslate with size=context.group_size %}Group ticket for {{ size }} people{% endblocktranslate %}{% endif %}
• {% trans "Status:" %} {{ context.ticket_status }}
• {% trans "Ticket ID:" %} <code>{{ context.ticket_id }}</code>{% if context.group_size and context.group_member_names %}
• {% trans "Other people:" %} {{ context.group_member_names|join:", " }}{% endif %}{% if context.ticket_note %}
• {% trans "Note:" %} {{ context.ticket_note }}{% endif %}
