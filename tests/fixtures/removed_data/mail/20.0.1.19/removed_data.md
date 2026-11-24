# mail 20.0.1.19: data this migration removes on purpose

`pre-migration-chat-member-indices` merges the chats between the same people into the most
recently active one (messages, followers and attachments move to it) and deletes the others with
their member rows.

```yaml
sets:
  D:
    absent_on_target: discuss_channel
removed:
  - table: discuss_channel
    where: "channel_type = 'chat' AND id IN D"
    reason: duplicate chat merged into the most recent chat between the same people
  - table: discuss_channel_member
    where: "channel_id IN <D>"
    reason: member rows of a merged duplicate chat (the kept chat has the same members)
moved:
  - table: mail_message
    where: "model = 'discuss.channel' AND res_id IN D"
    reason: messages of a merged chat move to the kept chat
```
