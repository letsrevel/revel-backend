{% load i18n %}🎉 {% blocktranslate with event=context.event_name %}<b>Spot Available!</b> for <b>{{ event }}</b>{% endblocktranslate %}

{% if context.is_cutoff_batch %}{% trans "Final call — the waitlist has opened to everyone." %}{% elif context.offer_id %}{% trans "You've been selected from the waitlist." %}{% else %}{% trans "The spot is not reserved for you: the first person to take it gets it." %}{% endif %}

{% if context.expires_at_formatted %}⏰ {% trans "Claim before" %} {{ context.expires_at_formatted }}{% if context.time_remaining_formatted %} ({{ context.time_remaining_formatted }}){% endif %}.

{% endif %}<a href="{{ context.event_url }}">{% if context.offer_id %}{% trans "Claim your spot" %}{% else %}{% trans "View Event" %}{% endif %}</a>
