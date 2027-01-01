FROM python:3.13-slim
COPY . /src
RUN pip install --no-cache-dir /src && rm -rf /src && useradd --no-create-home pocket
USER pocket
EXPOSE 8374
ENTRYPOINT ["pocketdpi"]
CMD ["serve", "--host", "0.0.0.0"]
