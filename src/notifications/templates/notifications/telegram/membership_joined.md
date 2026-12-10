{% load i18n %}**{% trans "New Member" %}**

{% if context.tier_name %}{% blocktranslate with name=context.member_name org=context.organization_name tier=context.tier_name %}**{{ name }}** joined **{{ org }}** ({{ tier }}).{% endblocktranslate %}{% else %}{% blocktranslate with name=context.member_name org=context.organization_name %}**{{ name }}** joined **{{ org }}**.{% endblocktranslate %}{% endif %}

{% trans "Email:" %} {{ context.member_email }}
{% if context.plan_name %}{% trans "Plan:" %} {{ context.plan_name }}
{% endif %}
[{% trans "View Members" %}]({{ context.frontend_url }})
