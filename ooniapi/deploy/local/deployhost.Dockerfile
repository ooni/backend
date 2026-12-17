# Stand-in backend host for testing ssh-deploy.sh locally. Set up the same way
# as the real hosts (README, "Host setup"): user ooniapi-deploy, a forced
# command in authorized_keys and a sudo rule for /opt/ooniapi/deploy.sh only.
FROM alpine:3.22
RUN apk add --no-cache bash docker-cli docker-cli-compose openssh-server sudo util-linux \
 && adduser -D -s /bin/sh ooniapi-deploy \
 && sed -i 's/^ooniapi-deploy:!/ooniapi-deploy:*/' /etc/shadow \
 && echo 'ooniapi-deploy ALL=(root) NOPASSWD: /opt/ooniapi/deploy.sh' > /etc/sudoers.d/ooniapi-deploy \
 && ssh-keygen -A
COPY --chmod=755 <<'SH' /entrypoint.sh
#!/bin/sh
set -e
ln -sfn "$DEPLOY_DIR" /opt/ooniapi
install -d -m 700 -o ooniapi-deploy /home/ooniapi-deploy/.ssh
printf 'restrict,command="set -f; exec sudo -n /opt/ooniapi/deploy.sh $SSH_ORIGINAL_COMMAND" %s\n' \
  "$(cat /etc/ooniapi-deploy.pub)" > /home/ooniapi-deploy/.ssh/authorized_keys
chown ooniapi-deploy /home/ooniapi-deploy/.ssh/authorized_keys
exec /usr/sbin/sshd -D -e
SH
ENTRYPOINT ["/entrypoint.sh"]
