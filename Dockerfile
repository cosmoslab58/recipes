FROM python:3.13-slim AS build
WORKDIR /src
RUN pip install --no-cache-dir jinja2==3.1.* pyyaml==6.*
COPY build.py ./
COPY recipes recipes
COPY templates templates
COPY static static
RUN python build.py /out

FROM nginxinc/nginx-unprivileged:alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /out /usr/share/nginx/html
