{% load i18n %}📅 {% if context.is_draft %}{% blocktranslate with series=context.event_series_name count counter=context.events_count %}{{ counter }} new draft event is waiting to be published for <b>{{ series }}</b>{% plural %}{{ counter }} new draft events are waiting to be published for <b>{{ series }}</b>{% endblocktranslate %}{% else %}{% blocktranslate with series=context.event_series_name count counter=context.events_count %}{{ counter }} new event scheduled for <b>{{ series }}</b>{% plural %}{{ counter }} new events scheduled for <b>{{ series }}</b>{% endblocktranslate %}{% endif %}

{% trans "Organization:" %} {{ context.organization_name }}

<a href="{{ context.series_url }}">{% trans "View Series" %}</a>
