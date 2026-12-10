{% load i18n %}{% blocktranslate with name=context.requester_name org=context.organization_name %}**{{ name }}** applied to join **{{ org }}** and is waiting for your review.{% endblocktranslate %}

{% if context.tier_name %}{% trans "Tier:" %} {{ context.tier_name }}
{% endif %}{% if context.plan_name %}{% trans "Plan:" %} {{ context.plan_name }}{% if context.plan_payment_method == "offline" %} ({% trans "paid directly to the organization" %}){% endif %}
{% endif %}{% if context.request_message %}
> {{ context.request_message }}
{% endif %}

[{% trans "Review Application" %}]({{ context.frontend_url }})
