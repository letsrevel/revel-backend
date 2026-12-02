{% load i18n %}{% if context.action == "created" %}{% blocktranslate with name=context.destination_name provider=context.provider_label org=context.organization_name hint=context.target_hint %}A {{ provider }} webhook destination called "{{ name }}" was added to {{ org }}. Its target is {{ hint }}.{% endblocktranslate %}{% else %}{% blocktranslate with name=context.destination_name provider=context.provider_label org=context.organization_name hint=context.target_hint %}The target of the {{ provider }} webhook destination "{{ name }}" of {{ org }} was changed. Its target is now {{ hint }}.{% endblocktranslate %}{% endif %}

{% trans "Revel sends event data of your organization to this target. If you did not expect this change, review your webhook destinations now." %}

<a href="{{context.action_url}}">{% trans "Review webhook destinations" %}</a>
