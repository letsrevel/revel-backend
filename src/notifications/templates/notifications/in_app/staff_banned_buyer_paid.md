{% load i18n %}{% if context.series_pass_name %}{% blocktranslate with amount=context.amount currency=context.currency holder=context.ticket_holder_name organization=context.organization_name pass_name=context.series_pass_name %}A payment of {{ amount }} {{ currency }} for the series pass {{ pass_name }} arrived from {{ holder }}, who is banned from {{ organization }}.{% endblocktranslate %}{% else %}{% blocktranslate with amount=context.amount currency=context.currency holder=context.ticket_holder_name organization=context.organization_name count tickets=context.ticket_count %}A payment of {{ amount }} {{ currency }} for a ticket arrived from {{ holder }}, who is banned from {{ organization }}.{% plural %}A payment of {{ amount }} {{ currency }} for {{ tickets }} tickets arrived from {{ holder }}, who is banned from {{ organization }}.{% endblocktranslate %}{% endif %}

{% if context.series_pass_name %}{% trans "The series pass is valid. You can keep it, or cancel it and refund the payment." %}{% else %}{% blocktranslate count tickets=context.ticket_count %}The ticket is valid. You can keep it, or cancel it and refund the payment.{% plural %}The tickets are valid. You can keep them, or cancel them and refund the payment.{% endblocktranslate %}{% endif %}

**{% trans "Payment Details:" %}**
- {% trans "Holder:" %} {{ context.ticket_holder_name }} ({{ context.ticket_holder_email }})
- {% trans "Event:" %} {{ context.event_name }}
{% if context.series_pass_name %}- {% trans "Series pass:" %} {{ context.series_pass_name }}
{% endif %}- {% trans "Tickets:" %} {{ context.ticket_count }}
- {% trans "Amount:" %} {{ context.amount }} {{ context.currency }}

[{% trans "Open the tickets in Revel" %}]({{ context.resolve_url }})
