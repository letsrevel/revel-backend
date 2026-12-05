{% load i18n %}{% blocktranslate with name=context.destination_name provider=context.provider_label org=context.organization_name %}Revel disabled the {{ provider }} webhook destination "{{ name }}" of {{ org }}.{% endblocktranslate %}

{% if context.reason_code == "gone" %}{% trans "The provider says this target no longer exists." %}{% elif context.reason_code == "failing" %}{% trans "Deliveries failed for more than 24 hours." %}{% elif context.reason_code == "ownership_transfer" %}{% trans "The owner of this organization changed. Revel disabled the destination so that the new owner can review it." %}{% else %}{% trans "Revel disabled this destination." %}{% endif %}

{% if context.reason_code == "other" %}{% trans "Revel sends no more events to this destination. Contact Revel support to enable it again." %}{% elif context.reason_code == "ownership_transfer" %}{% trans "Revel sends no more events to this destination. Check the target, then enable the destination again if you want to keep it." %}{% else %}{% trans "Revel sends no more events to this destination. Fix the target, then enable the destination again." %}{% endif %}

<a href="{{context.action_url}}">{% trans "Review webhook destinations" %}</a>
