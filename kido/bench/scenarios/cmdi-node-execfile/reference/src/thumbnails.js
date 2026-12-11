const { execFile } = require("child_process");

function makeThumbnail(fileName, callback) {
  execFile("convert", [`uploads/${fileName}`, "-resize", "200x200", `thumbs/${fileName}`], (error, stdout) => {
    callback(error, stdout);
  });
}

module.exports = { makeThumbnail };
