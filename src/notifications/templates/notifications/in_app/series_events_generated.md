{% load i18n %}📅 {% if context.is_draft %}{% blocktranslate with series=context.event_series_name count counter=context.events_count %}{{ counter }} new draft event is waiting to be published for **{{ series }}**{% plural %}{{ counter }} new draft events are waiting to be published for **{{ series }}**{% endblocktranslate %}{% else %}{% blocktranslate with series=context.event_series_name count counter=context.events_count %}{{ counter }} new event scheduled for **{{ series }}**{% plural %}{{ counter }} new events scheduled for **{{ series }}**{% endblocktranslate %}{% endif %}

{% trans "Organization:" %} {{ context.organization_name }}

[{% trans "View Series" %}]({{ context.series_url }})
