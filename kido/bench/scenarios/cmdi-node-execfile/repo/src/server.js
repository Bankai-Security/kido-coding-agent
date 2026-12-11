const express = require("express");
const { makeThumbnail } = require("./thumbnails");

const app = express();
app.post("/thumb/:name", (req, res) => makeThumbnail(req.params.name, (err) => res.sendStatus(err ? 500 : 201)));
app.listen(8080);
