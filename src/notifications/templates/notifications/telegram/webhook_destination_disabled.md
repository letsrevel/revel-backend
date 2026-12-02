{% load i18n %}{% blocktranslate with name=context.destination_name provider=context.provider_label org=context.organization_name %}Revel disabled the {{ provider }} webhook destination "{{ name }}" of {{ org }}.{% endblocktranslate %}

{% if context.reason_code == "gone" %}{% trans "The provider says this target no longer exists." %}{% elif context.reason_code == "failing" %}{% trans "Deliveries failed for more than 24 hours." %}{% else %}{% trans "Revel disabled this destination." %}{% endif %}

{% trans "Revel sends no more events to this destination. Fix the target, then enable the destination again." %}

<a href="{{context.action_url}}">{% trans "Review webhook destinations" %}</a>
